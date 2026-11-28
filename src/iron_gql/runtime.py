import asyncio
import inspect
import json
import threading
import weakref
from collections.abc import AsyncGenerator
from collections.abc import Awaitable
from collections.abc import Callable
from collections.abc import Generator
from collections.abc import Mapping
from collections.abc import MutableMapping
from contextlib import AsyncExitStack
from contextlib import ExitStack
from contextlib import asynccontextmanager
from contextlib import contextmanager
from copy import replace
from dataclasses import dataclass
from dataclasses import field
from http.cookiejar import CookieJar
from types import MappingProxyType
from typing import IO
from typing import Any
from typing import Literal
from typing import Self
from typing import TypedDict
from typing import TypeIs
from typing import Unpack
from typing import cast

import httpx2
import pydantic
from httpx2.websockets import ASGIWebSocketTransport
from httpx2.websockets import AsyncWebSocketClient
from httpx2.websockets import WebSocketClient

from iron_gql.call import Call
from iron_gql.call import CallLimits
from iron_gql.call import RequestOptions
from iron_gql.errors import ResponseProtocolError
from iron_gql.errors import SubscriptionInterruptedError
from iron_gql.errors import TransportError
from iron_gql.protocol import ProtocolModels
from iron_gql.protocol import protocol_models
from iron_gql.response import raise_for_status
from iron_gql.response import response_body
from iron_gql.slots import OMITTED
from iron_gql.slots import FragmentDefinitionType
from iron_gql.slots import GQLBindableFragment
from iron_gql.slots import GQLFragment
from iron_gql.slots import SlotReader
from iron_gql.slots import SlotReaders
from iron_gql.sse import async_graphql_sse_subscribe
from iron_gql.sse import graphql_sse_subscribe
from iron_gql.transport import own_error
from iron_gql.transport import reading_body
from iron_gql.transport import translated
from iron_gql.websockets import HangingUpSession
from iron_gql.websockets import async_graphql_ws_subscribe
from iron_gql.websockets import graphql_ws_subscribe
from iron_gql.websockets import ws_url

DEFAULT_CONNECT_TIMEOUT = 10
DEFAULT_TIMEOUT = 10

# ASGI carries heterogeneous values, so `object` rather than `Any`: a fake that
# reads a scope key has to narrow it, and the type checker keeps that honest.
type ASGIScope = MutableMapping[str, object]
type ASGIEvent = MutableMapping[str, object]
type ASGIReceive = Callable[[], Awaitable[ASGIEvent]]
type ASGISend = Callable[[ASGIEvent], Awaitable[None]]
type _JSONValue = (
    bool | int | float | str | list[_JSONValue] | dict[str, _JSONValue] | None
)

ASGIApp = Callable[[ASGIScope, ASGIReceive, ASGISend], Awaitable[None]]


class FileVar:
    """A file to be uploaded via GraphQL multipart request."""

    def __init__(
        self,
        f: IO[bytes] | bytes,
        *,
        filename: str | None = None,
        content_type: str | None = None,
    ):
        """Args:
        f: File-like object opened in binary mode, or raw bytes.
        filename: Name sent to the server; defaults to a numeric index.
        content_type: MIME type; when omitted, httpx2 infers it.
        """
        self.f = f
        self.filename = filename
        self.content_type = content_type


# The options of an operation: those of its client under the same names, which
# refine the client's (ADR 0010).
class GQLOperationOptions(TypedDict, total=False):
    headers: dict[str, str] | None
    connect_timeout: float | None
    timeout: float | None
    stream_idle_timeout: float | None
    httpx_options: Mapping[str, Any] | None


# The options of a client that a generated module takes as a dict (ADR 0008):
# the constructor's parameters but those the generator has options of its own
# for -- the endpoint, the subscription protocol and the model base.
class GQLClientOptions(GQLOperationOptions, total=False):
    pass


class AsyncGQLClientOptions(GQLClientOptions, total=False):
    target_app: ASGIApp | None


# The settings of a request of `httpx2` that an operation may hold in its
# `httpx_options`: those of a call but the headers, an option of their own. Below
# are those the client sets itself, with what to do instead.
_REQUEST_OPTIONS = sorted(
    (RequestOptions.__required_keys__ | RequestOptions.__optional_keys__) - {"headers"}
)
_SENDS_THE_OPERATION = "drop it, the client sends the operation itself"
_OWNED_REQUEST_OPTIONS: Mapping[str, str] = {
    "method": _SENDS_THE_OPERATION,
    "url": _SENDS_THE_OPERATION,
    "content": _SENDS_THE_OPERATION,
    "data": _SENDS_THE_OPERATION,
    "files": _SENDS_THE_OPERATION,
    "json": _SENDS_THE_OPERATION,
    "params": _SENDS_THE_OPERATION,
    "headers": "use the option headers of the operation",
    "cookies": "drop it, the client keeps its cookies itself",
    "timeout": (
        "use the options connect_timeout, timeout and stream_idle_timeout "
        "of the operation"
    ),
}


# Refuses options an operation does not take: the names first, then the keys of
# `httpx_options`. The values are `httpx2`'s to judge.
def _check_operation_options(options: GQLOperationOptions) -> None:
    known = GQLOperationOptions.__optional_keys__
    unknown = [repr(name) for name in options if name not in known]
    if unknown:
        msg = (
            f"An operation does not take the options {', '.join(unknown)}; "
            f"correct the spelling or drop them: it takes {', '.join(sorted(known))}"
        )
        raise TypeError(msg)
    httpx_options = _or_empty(options.get("httpx_options"))
    owned = [
        f"{key!r} ({hint})"
        for key, hint in _OWNED_REQUEST_OPTIONS.items()
        if key in httpx_options
    ]
    # `httpx2` would put it over the limits of the operation without a word.
    extensions: object = httpx_options.get("extensions")
    if isinstance(extensions, Mapping) and "timeout" in extensions:
        hint = _OWNED_REQUEST_OPTIONS["timeout"]
        owned.append(f"'timeout' in 'extensions' ({hint})")
    if owned:
        msg = (
            "httpx_options of an operation holds keys the client sets itself: "
            f"{', '.join(owned)}"
        )
        raise ValueError(msg)
    foreign = [repr(key) for key in httpx_options if key not in _REQUEST_OPTIONS]
    if foreign:
        msg = (
            "httpx_options of an operation holds keys that a request does not "
            f"take: {', '.join(foreign)}; it takes {', '.join(_REQUEST_OPTIONS)}: "
            "correct the spelling, or pass the settings of a connection to the client"
        )
        raise TypeError(msg)


# Only `None` stands for an empty layer: what a mapping is worth as a condition
# does not matter.
def _or_empty[T](mapping: Mapping[str, T] | None) -> Mapping[str, T]:
    return {} if mapping is None else mapping


# A header name has no case: its last spelling stands for all of them.
def _merged_headers(*layers: Mapping[str, str] | None) -> dict[str, str]:
    merged = {
        name.lower(): (name, value)
        for layer in layers
        for name, value in _or_empty(layer).items()
    }
    return dict(merged.values())


# Checked options with a later layer over them, in dicts of their own: the dict
# options merge by key, any other is replaced (ADR 0010).
def _refined(
    options: GQLOperationOptions, layer: GQLOperationOptions
) -> GQLOperationOptions:
    refined: GQLOperationOptions = {**options, **layer}
    if "headers" in refined:
        refined["headers"] = _merged_headers(
            options.get("headers"), layer.get("headers")
        )
    if "httpx_options" in refined:
        refined["httpx_options"] = {
            **_or_empty(options.get("httpx_options")),
            **_or_empty(layer.get("httpx_options")),
        }
    return refined


# The options stay out of `repr`: headers and `auth` hold credentials.
@dataclass(frozen=True, slots=True, kw_only=True, repr=False, eq=False)
class GQLOperation:
    _options: GQLOperationOptions = field(default_factory=GQLOperationOptions)

    @property
    def options(self) -> GQLOperationOptions:
        return _refined({}, self._options)

    def with_options(self, **options: Unpack[GQLOperationOptions]) -> Self:
        _check_operation_options(options)
        return replace(self, _options=_refined(self._options, options))

    def with_timeout(self, timeout: float | None) -> Self:
        return self.with_options(timeout=timeout)

    def with_headers(self, headers: dict[str, str] | None) -> Self:
        return self.with_options(headers=headers)


# The base every generated template class derives from. Deliberately empty: a
# template is not executable and carries no state — it only exposes `bind()`,
# and each of its bindings is a `GQLBoundOperation` of its own. It exists so the
# generated `gql()`'s catch-all overload can name a type that covers a template,
# instead of widening to `object` and stripping every `gql(some_variable)` in
# the module of its typing.
class GQLTemplate:
    pass


# A generated definition class and the typenames on which it is reachable in the
# slot. One entry per fragment read in one slot of a combination.
type SlotReaderSpec = tuple[FragmentDefinitionType, frozenset[str]]
# `exec_source` and the readable-fragment spec for each slot. A template keeps
# one such entry per discovered combination in `_binding_specs`: the document
# text and the per-slot reader table.
type BoundSpec = tuple[str, dict[str, tuple[SlotReaderSpec, ...]]]


def _applied_value(
    fragment: GQLBindableFragment[pydantic.BaseModel, Any], name: str
) -> object:
    if name in fragment.fragment_args__:
        return fragment.fragment_args__[name]
    return OMITTED


def _canonical_request_json(value: object) -> str:
    # The JSON model is first produced by the same public encoder the query
    # transport uses. In particular, object key `1` becomes `"1"` before sorting; a
    # separate implementation of that conversion would duplicate httpx2's wire
    # contract. The request is only encoded, not sent.
    encoded = httpx2.Request("POST", "http://request-shape.invalid", json=value).content
    adapter: pydantic.TypeAdapter[_JSONValue] = pydantic.TypeAdapter(_JSONValue)
    normalized = adapter.validate_json(encoded)
    return json.dumps(
        normalized,
        ensure_ascii=False,
        separators=(",", ":"),
        allow_nan=False,
        sort_keys=True,
    )


def _request_shape(value: object) -> tuple[str, tuple[tuple[str, int], ...]]:
    # One applied value as the request carries it: the JSON `execute` would
    # send for it, plus every file riding along beside it -- which file, and
    # where in the value it sits.
    #
    # Compared instead of the objects themselves because `==` and the wire
    # disagree in both directions. It erases distinctions the request keeps --
    # `1 == True` and `1 == 1.0` are both true in Python, while a JSON scalar
    # receives `1`, `true` and `1.0`, three different values -- so two
    # applications that ask for different requests looked agreed, and the
    # second slot silently got the first one's value. And it keeps one the
    # wire erases: a `FileVar` serializes to `null` with the bytes riding in
    # the multipart body instead, so the JSON alone would call two different
    # uploads the same request.
    #
    # The whole `files` mapping, not the identities alone: what the multipart
    # body says about a file is a pair, and dropping the path answered "same
    # request" for one file offered at two different places -- `[file, None]`
    # and `[None, file]` have the same JSON (`[null, null]`) and the same
    # identity, and the merge then sent the first application's position for
    # both. Keeping only the paths loses the other half by the same argument.
    #
    # `serialize_variables` rather than a comparison of its own: it is what
    # `execute` sends, both halves of what it returns, and a second
    # implementation of "the same request" would be a copy to keep in step
    # with it.
    serialized, files = serialize_variables({"value": value})
    placements = tuple(sorted((path, id(file)) for path, file in files.items()))
    return _canonical_request_json(serialized), placements


def _same_request(value: object, other: object) -> bool:
    # `OMITTED` is no value and has no wire form: absence is what it asks
    # for, and only another absence agrees with it.
    if value is OMITTED or other is OMITTED:
        return value is other
    return _request_shape(value) == _request_shape(other)


def _merged_fragment_args(
    passed: Mapping[str, tuple[GQLBindableFragment[pydantic.BaseModel, Any], ...]],
) -> dict[str, object]:
    # Generation proves that different direct factories own disjoint variable
    # names. Only repeated applications of one factory stay dynamic: their
    # concrete values appear only at bind(), and before merging each application
    # must describe the same request.
    applications: dict[
        FragmentDefinitionType,
        list[tuple[str, GQLBindableFragment[pydantic.BaseModel, Any]]],
    ] = {}
    for slot, fragments in passed.items():
        for fragment in fragments:
            applications.setdefault(fragment.definition_type, []).append((
                slot,
                fragment,
            ))
    merged: dict[str, object] = {}
    for group in applications.values():
        _first_slot, first = _agreed_application(group[0][1].fragment_name__, group)
        merged.update(first.fragment_args__)
    return merged


def _agreed_application(
    fragment_name: str,
    group: list[tuple[str, GQLBindableFragment[pydantic.BaseModel, Any]]],
) -> tuple[str, GQLBindableFragment[pydantic.BaseModel, Any]]:
    # The one application every other one of the same fragment agrees with,
    # compared over the union of the names they wrote rather than over the keys
    # they happen to share: `with_args(width=100)` and `with_args(width=100,
    # size="LARGE")` overlap on every key the first one has, and merging by
    # presence alone therefore sent `size` for both spreads while the slot that
    # left it out had asked for the schema default. Whichever name they part
    # on is the one named in the diagnostic; the rest of the merge above then
    # reads a single agreed state per fragment.
    #
    # "Agree" is `_same_request`, not `==`: two applications agree exactly
    # when the request they ask for is the same one.
    first_entry, *rest = group
    first_slot, first = first_entry
    for other_slot, other in rest:
        for name in sorted(first.fragment_args__.keys() | other.fragment_args__.keys()):
            value = _applied_value(first, name)
            other_value = _applied_value(other, name)
            if _same_request(value, other_value):
                continue
            raise ValueError(
                _conflicting_value_message(
                    name=name,
                    first_owner=f"fragment '{fragment_name}' in slot '{first_slot}'",
                    second_owner=f"fragment '{fragment_name}' in slot '{other_slot}'",
                )
            )
    return first_entry


def _conflicting_value_message(
    *, name: str, first_owner: str, second_owner: str
) -> str:
    return (
        f"conflicting values for fragment variable ${name}: "
        f"{first_owner} and {second_owner} assign different request values. "
        f"The expanded document declares ${name} once, so "
        "every application of a fragment in one bind has to agree on it"
    )


@dataclass(frozen=True, slots=True, kw_only=True, repr=False, eq=False)
class GQLBoundOperation(GQLOperation):
    _exec_source: str
    _slot_readers: SlotReaders
    _fragment_args: Mapping[str, object]

    @property
    def exec_source(self) -> str:
        return self._exec_source

    @property
    def slot_readers(self) -> SlotReaders:
        return self._slot_readers

    @property
    def fragment_args(self) -> Mapping[str, object]:
        return self._fragment_args

    @classmethod
    def bound__(
        cls,
        spec: BoundSpec,
        passed: Mapping[str, tuple[GQLBindableFragment[pydantic.BaseModel, Any], ...]],
    ) -> Self:
        # Here the static slot phantom meets the runtime class shared by all
        # combinations. `render._bind_impl` calls the method right after looking
        # up `spec` in the template binding specs. Applications supply only
        # fragment variables; readers are created from the generated definition
        # classes inside the spec. So the definition and all applications of one
        # factory share projection identity.
        exec_source, definitions_by_slot = spec
        return cls(
            _exec_source=exec_source,
            _slot_readers=MappingProxyType({
                slot: tuple(
                    SlotReader(
                        cast(
                            "Callable[[], GQLFragment[pydantic.BaseModel, Any]]",
                            definition_type,
                        )(),
                        typenames,
                    )
                    for definition_type, typenames in entries
                )
                for slot, entries in definitions_by_slot.items()
            }),
            _fragment_args=MappingProxyType(_merged_fragment_args(passed)),
        )


def _build_payload(
    query: str, variables: dict[str, Any]
) -> tuple[dict[str, Any], dict[str, FileVar]]:
    payload: dict[str, Any] = {"query": query}
    serialized_vars, files = serialize_variables(variables)
    if serialized_vars:
        payload["variables"] = serialized_vars
    return payload, files


type _FileStreams = dict[str, tuple[str, Any] | tuple[str, Any, str]]


# How `httpx2` takes the body of a request: JSON, or multipart with files.
class _RequestContent(TypedDict, total=False):
    json: dict[str, Any]
    data: dict[str, str]
    files: _FileStreams


def _request_content(query: str, variables: dict[str, Any]) -> _RequestContent:
    payload, files = _build_payload(query, variables)
    if not files:
        return {"json": payload}
    body, file_streams = _multipart_body(payload, files)
    return {"data": body, "files": file_streams}


def _multipart_body(
    payload: dict[str, Any], files: dict[str, FileVar]
) -> tuple[dict[str, str], _FileStreams]:
    file_map: dict[str, list[str]] = {}
    file_streams: _FileStreams = {}

    for i, (path, file_var) in enumerate(files.items()):
        key = str(i)
        file_map[key] = [path]
        name = file_var.filename or key
        if file_var.content_type:
            file_streams[key] = (name, file_var.f, file_var.content_type)
        else:
            file_streams[key] = (name, file_var.f)

    body = {"operations": json.dumps(payload), "map": json.dumps(file_map)}
    return body, file_streams


def _parse_query_response[T: pydantic.BaseModel](
    response: httpx2.Response,
    result_type: type[T],
    slot_readers: SlotReaders | None,
    models: ProtocolModels,
) -> T:
    raise_for_status(response, models)
    body = response_body(response, models)
    if body.data is None:
        msg = "No data in response"
        raise ResponseProtocolError(msg, status_code=response.status_code)

    return result_type.model_validate(body.data, context=slot_readers)


# GraphQL over HTTP: a client that does not know whether its server speaks
# the GraphQL media type asks for it first and for JSON after it. A
# subscription keeps the `Accept: text/event-stream` httpx2 gives a stream:
# the reference graphql-sse server opens one for exactly that value only.
_QUERY_ACCEPT = "application/graphql-response+json, application/json;q=0.9"


def _caller_accept(headers: dict[str, str]) -> str | None:
    return httpx2.Headers(headers).get("Accept")


# The headers of one request: an `Accept` the caller set goes as it is, empty
# too -- the call's over the client's -- and `default` stands in for none.
# The client's is repeated in the call because httpx2 puts its own over it
# for a stream.
def _with_accept(
    caller_accept: str | None, default: str | None, headers: dict[str, str]
) -> dict[str, str]:
    accept = default if caller_accept is None else caller_accept
    merged = httpx2.Headers() if accept is None else httpx2.Headers({"Accept": accept})
    merged.update(headers)
    return dict(merged)


# How `subscribe` reaches the server. Named by the caller, because the two
# are not interchangeable: a server speaks one of them.
type SubscriptionProtocol = Literal["graphql-sse", "graphql-transport-ws"]

_SSE_NEEDS_A_SOCKET = (
    "graphql-sse subscriptions need a live server: the ASGI transport of httpx2 "
    "holds the response body until the app returns. Serve the app with "
    "iron_gql.testing.server.async_live_asgi_server and pass its URL instead "
    "of target_app"
)


def _subscription_payload(query: str, variables: dict[str, Any]) -> dict[str, Any]:
    payload, files = _build_payload(query, variables)
    if files:
        msg = "File uploads are not supported in subscriptions"
        raise TypeError(msg)
    return payload


# What a client brings to every call of an operation, beside the headers and
# the settings its `httpx2` client holds.
@dataclass(frozen=True, slots=True, kw_only=True)
class _CallDefaults:
    accept: str | None
    limits: CallLimits

    # `accept` stands in for an `Accept` that neither the client nor the
    # operation has. The options are checked here too: a caller of the client
    # itself passes them past `with_options`.
    def call(self, options: GQLOperationOptions, *, accept: str | None = None) -> Call:
        _check_operation_options(options)
        limits = self.limits
        return Call(
            CallLimits(
                connect_timeout=options.get("connect_timeout", limits.connect_timeout),
                timeout=options.get("timeout", limits.timeout),
                stream_idle_timeout=options.get(
                    "stream_idle_timeout", limits.stream_idle_timeout
                ),
            ),
            headers=_with_accept(
                self.accept, accept, _merged_headers(options.get("headers"))
            ),
            httpx_options=_or_empty(options.get("httpx_options")),
        )


# The base a client takes from its module in `use_client`: one built without a
# base takes the module's, one built with another refuses it -- a test client
# parses the way the module's own does.
def _adopted(
    own: type[pydantic.BaseModel] | None, module_base: type[pydantic.BaseModel]
) -> type[pydantic.BaseModel]:
    if own is None or own is module_base:
        return module_base
    msg = (
        f"The client parses on model_base={own.__module__}.{own.__qualname__}, "
        f"its module on {module_base.__module__}.{module_base.__qualname__}: "
        "pass the module's base or none"
    )
    raise ValueError(msg)


# The transport of one event loop and the hook that closes it as the loop ends.
@dataclass(slots=True)
class _LoopTransport:
    http: httpx2.AsyncClient
    hook: AsyncGenerator[None]
    closing: asyncio.Task[None] | None = None

    # One closing per transport, which every `close()` in its loop awaits: a
    # second `aclose()` of a hook still closing would raise instead of waiting.
    # Only the loop's own thread starts it, so no lock guards it -- nor may
    # one be held: under an eager task factory the hook runs at once, and it
    # takes the client's lock.
    def closing_in(self, loop: asyncio.AbstractEventLoop) -> asyncio.Task[None]:
        if self.closing is None:
            self.closing = loop.create_task(self.hook.aclose())
        return self.closing


# The keys of `httpx_options` that the client keeps to itself, and what to do
# instead: it sets the first four, and a transport shared between the `httpx2`
# clients it opens would be closed by the first of them to close.
_IN_PROCESS_HINT = "to call an app in process, pass target_app to AsyncGQLClient"
_OWNED_HTTPX_OPTIONS: Mapping[str, str] = {
    "base_url": "pass base_url to the client",
    "headers": "pass headers to the client",
    "timeout": ("pass connect_timeout, timeout and stream_idle_timeout to the client"),
    "cookies": "drop it, the client keeps its cookies itself",
    "transport": _IN_PROCESS_HINT,
    "mounts": _IN_PROCESS_HINT,
}


# The settings for each `httpx2` client that a client opens: a copy, with every
# key judged here, where the client is created -- an async client opens its
# first `httpx2` client with its first operation. The values are `httpx2`'s to
# judge.
def _checked_httpx_options(
    http_type: type[httpx2.Client | httpx2.AsyncClient],
    httpx_options: Mapping[str, Any] | None,
) -> dict[str, Any]:
    options = {} if httpx_options is None else dict(httpx_options)
    owned = [
        f"{key!r} ({hint})"
        for key, hint in _OWNED_HTTPX_OPTIONS.items()
        if key in options
    ]
    if owned:
        msg = f"httpx_options holds keys the client owns: {', '.join(owned)}"
        raise ValueError(msg)
    known = inspect.signature(http_type).parameters
    unknown = [repr(key) for key in options if key not in known]
    if unknown:
        msg = (
            f"httpx_options holds keys that httpx2.{http_type.__name__} of httpx2 "
            f"{httpx2.__version__} does not take: {', '.join(unknown)}; "
            "correct the spelling or drop them"
        )
        raise TypeError(msg)
    return options


# The constructors of `httpx2` as a client calls them: `httpx_options` is open,
# so no type here can name their parameters.
_open_http: Callable[..., httpx2.Client] = httpx2.Client
_open_async_http: Callable[..., httpx2.AsyncClient] = httpx2.AsyncClient

_PROXY_PAST_THE_APP = (
    "httpx_options sets proxy on a client with target_app: httpx2 would send the "
    "requests to the proxy instead of the app. Drop one of the two"
)

_REQUESTING = "Sending the request"
_OPENING_WS = "Opening the WebSocket"

_CLOSED = (
    "The client is closed: close() is final, and a closed client sends no "
    "request and opens no subscription. Create a new client instead"
)


# How one WebSocket session went, read once the task groups of
# `httpx2.websockets` are done: `own` is what this side of it failed with, the
# body of the caller's `with` included, which those groups wrap in groups of
# their own on its way out; `broken` is the type of a broken connection.
@dataclass
class _WSSide:
    own: BaseException | None = None
    broken: type[TransportError] = TransportError

    @contextmanager
    def recording(self) -> Generator[None]:
        try:
            yield
        except BaseException as exc:
            self.own = exc
            raise


class AsyncGQLClient:
    def __init__(
        self,
        *,
        base_url: str,
        subscription_protocol: SubscriptionProtocol,
        target_app: ASGIApp | None = None,
        headers: dict[str, str] | None = None,
        connect_timeout: float | None = DEFAULT_CONNECT_TIMEOUT,
        timeout: float | None = DEFAULT_TIMEOUT,
        stream_idle_timeout: float | None = None,
        httpx_options: Mapping[str, Any] | None = None,
        model_base: type[pydantic.BaseModel] | None = None,
    ):
        options = _checked_httpx_options(httpx2.AsyncClient, httpx_options)
        if target_app is not None and options.get("proxy") is not None:
            raise ValueError(_PROXY_PAST_THE_APP)
        self._httpx_options = options
        self._endpoint_url = httpx2.URL(base_url)
        self._subscription_protocol: SubscriptionProtocol = subscription_protocol
        self._model_base = model_base
        self._target_app = target_app
        self._headers = _merged_headers(headers)
        self._defaults = _CallDefaults(
            accept=_caller_accept(self._headers),
            limits=CallLimits(
                connect_timeout=connect_timeout,
                timeout=timeout,
                stream_idle_timeout=stream_idle_timeout,
            ),
        )
        # One jar for every transport: a cookie a response sets in one loop
        # goes out with the next request whatever loop sends it. httpx2 shares
        # a `CookieJar` it is given, where it would copy its own `Cookies`.
        self._cookies = CookieJar()
        # An httpx2 pool is bound to the loop it opened its connections in, so
        # each loop the client runs in gets a transport of its own, closed by a
        # hook when that loop shuts down its async generators.
        self._transports: dict[asyncio.AbstractEventLoop, _LoopTransport] = {}
        # Guards the entries and `_closed` across the threads whose loops share
        # the client. Held for bookkeeping only -- never over I/O or an
        # `await` -- and not at all by a request whose loop has its transport.
        self._lock = threading.Lock()
        self._closed = False

    # The base the client parses the protocol on; `pydantic.BaseModel` when
    # none was given.
    @property
    def model_base(self) -> type[pydantic.BaseModel]:
        return self._model_base or pydantic.BaseModel

    def adopt_model_base(self, module_base: type[pydantic.BaseModel]) -> None:
        self._model_base = _adopted(self._model_base, module_base)

    @property
    def _models(self) -> ProtocolModels:
        return protocol_models(self.model_base)

    # The transport of the running loop, opened on the loop's first operation.
    # An operation takes it once and keeps it to its end.
    async def _transport(self) -> httpx2.AsyncClient:
        loop = asyncio.get_running_loop()
        entry = self._transports.get(loop)
        if entry is not None:
            if self._closed:
                raise RuntimeError(_CLOSED)
            return entry.http
        with self._lock:
            if self._closed:
                raise RuntimeError(_CLOSED)
            self._drop_closed_loops()
            http = _open_async_http(
                transport=(
                    httpx2.ASGITransport(app=self._target_app)
                    if self._target_app
                    else None
                ),
                headers=self._headers,
                cookies=self._cookies,
                **self._httpx_options,
            )
            hook = self._closed_with(loop, http)
            self._transports[loop] = _LoopTransport(http, hook)
        # The first step registers the hook with the running loop, whose
        # `shutdown_asyncgens` -- `asyncio.run`, `asyncio.Runner` -- then
        # closes it. The entry keeps it alive until then: a hook the collector
        # took would close the transport under a live loop.
        await anext(hook)
        return http

    # `shutdown_asyncgens` closes the async generators of a loop all at once,
    # in no set order. An operation that the cleanup of another generator
    # starts meanwhile may find this transport closing, or, once it is gone,
    # open a transport whose hook the shutdown no longer reaches -- that one is
    # left to the collector, as under a loop closed by hand. Accepted: the
    # alternative, waiting for operations in flight, still misses the late ones.
    async def _closed_with(
        self, loop: asyncio.AbstractEventLoop, http: httpx2.AsyncClient
    ) -> AsyncGenerator[None]:
        try:
            yield
        finally:
            try:
                await http.aclose()
            finally:
                with self._lock:
                    del self._transports[loop]

    # A loop closed without `shutdown_asyncgens` never runs its hook, and its
    # transport cannot be closed from another loop: the entry goes, the
    # transport to the collector.
    def _drop_closed_loops(self) -> None:
        for loop in [loop for loop in self._transports if loop.is_closed()]:
            del self._transports[loop]

    async def query[T: pydantic.BaseModel](
        self,
        result_type: type[T],
        query: str,
        *,
        variables: dict[str, Any],
        options: GQLOperationOptions,
        slot_readers: SlotReaders | None = None,
    ) -> T:
        content = _request_content(query, variables)
        call = self._defaults.call(options, accept=_QUERY_ACCEPT)
        transport = await self._transport()
        with translated(_REQUESTING):
            async with transport.stream(
                "POST", self._endpoint_url, **call.request, **content
            ) as response:
                with reading_body(response):
                    await response.aread()
        return _parse_query_response(response, result_type, slot_readers, self._models)

    @asynccontextmanager
    async def subscribe[T: pydantic.BaseModel](
        self,
        result_type: type[T],
        query: str,
        *,
        variables: dict[str, Any],
        options: GQLOperationOptions,
        slot_readers: SlotReaders | None = None,
    ) -> AsyncGenerator[AsyncGenerator[T]]:
        payload = _subscription_payload(query, variables)
        call = self._defaults.call(options)
        match self._subscription_protocol:
            case "graphql-sse":
                transport = await self._transport()
                if self._target_app is not None:
                    raise ValueError(_SSE_NEEDS_A_SOCKET)
                async with async_graphql_sse_subscribe(
                    transport,
                    self._endpoint_url,
                    payload,
                    call=call,
                    result_type=result_type,
                    slot_readers=slot_readers,
                    models=self._models,
                ) as stream:
                    yield stream
            case "graphql-transport-ws":
                async with self._ws_subscribe(
                    result_type, payload, call, slot_readers
                ) as stream:
                    yield stream

    @asynccontextmanager
    async def _ws_subscribe[T: pydantic.BaseModel](
        self,
        result_type: type[T],
        payload: dict[str, Any],
        call: Call,
        slot_readers: SlotReaders | None,
    ) -> AsyncGenerator[AsyncGenerator[T]]:
        side = _WSSide()
        surfaced: BaseException | None = None
        try:
            async with AsyncExitStack() as stack:
                with side.recording():
                    stream = await self._open_ws_stream(
                        stack, result_type, payload, call, slot_readers
                    )
                    side.broken = SubscriptionInterruptedError
                    yield stream
        except BaseExceptionGroup as group:
            surfaced = _surfaced(group, side.own, side.broken)
        # Outside the handler: raised in it, the exception would take the group
        # for its `__context__`.
        if surfaced is not None:
            raise surfaced

    # The results of a session open until `stack` unwinds.
    async def _open_ws_stream[T: pydantic.BaseModel](
        self,
        stack: AsyncExitStack,
        result_type: type[T],
        payload: dict[str, Any],
        call: Call,
        slot_readers: SlotReaders | None,
    ) -> AsyncGenerator[T]:
        # A websocket needs a transport of its own under `target_app`, so the
        # session gets a client of its own built from the loop's transport.
        transport = await self._transport()
        url = str(ws_url(self._endpoint_url))
        http = await stack.enter_async_context(
            _open_async_http(
                transport=(
                    ASGIWebSocketTransport(self._target_app)
                    if self._target_app
                    else None
                ),
                headers=transport.headers,
                cookies=self._cookies,
                **self._httpx_options,
            )
        )
        with translated(_OPENING_WS):
            ws = await stack.enter_async_context(
                AsyncWebSocketClient(http).connect(
                    url, subprotocols=["graphql-transport-ws"], **call.request
                )
            )
        return await async_graphql_ws_subscribe(
            ws, result_type, payload, call.limits, slot_readers, self._models
        )

    # Final in every loop. The transport of the running loop is closed before
    # `close()` returns; those of other live loops close as their loops end,
    # or on a `close()` called from them.
    async def close(self) -> None:
        loop = asyncio.get_running_loop()
        with self._lock:
            self._closed = True
            self._drop_closed_loops()
            entry = self._transports.get(loop)
        if entry is not None:
            # A cancelled caller leaves the closing to the others waiting on it.
            await asyncio.shield(entry.closing_in(loop))


class GQLClient:
    def __init__(
        self,
        *,
        base_url: str,
        subscription_protocol: SubscriptionProtocol,
        headers: dict[str, str] | None = None,
        connect_timeout: float | None = DEFAULT_CONNECT_TIMEOUT,
        timeout: float | None = DEFAULT_TIMEOUT,
        stream_idle_timeout: float | None = None,
        httpx_options: Mapping[str, Any] | None = None,
        model_base: type[pydantic.BaseModel] | None = None,
    ):
        self._endpoint_url = httpx2.URL(base_url)
        self._subscription_protocol: SubscriptionProtocol = subscription_protocol
        self._model_base = model_base
        own_headers = _merged_headers(headers)
        self._defaults = _CallDefaults(
            accept=_caller_accept(own_headers),
            limits=CallLimits(
                connect_timeout=connect_timeout,
                timeout=timeout,
                stream_idle_timeout=stream_idle_timeout,
            ),
        )
        http = _open_http(
            headers=own_headers,
            **_checked_httpx_options(httpx2.Client, httpx_options),
        )
        self._http = http
        # Closes the pool when the client is collected or the interpreter
        # exits: a generated module's client has no owner to call `close()`.
        # The finalizer holds the pool's `close`, not the client -- holding the
        # client would keep it alive and the finalizer would never fire.
        self._finalizer = weakref.finalize(self, http.close)

    # The base the client parses the protocol on; `pydantic.BaseModel` when
    # none was given.
    @property
    def model_base(self) -> type[pydantic.BaseModel]:
        return self._model_base or pydantic.BaseModel

    def adopt_model_base(self, module_base: type[pydantic.BaseModel]) -> None:
        self._model_base = _adopted(self._model_base, module_base)

    @property
    def _models(self) -> ProtocolModels:
        return protocol_models(self.model_base)

    def query[T: pydantic.BaseModel](
        self,
        result_type: type[T],
        query: str,
        *,
        variables: dict[str, Any],
        options: GQLOperationOptions,
        slot_readers: SlotReaders | None = None,
    ) -> T:
        content = _request_content(query, variables)
        call = self._defaults.call(options, accept=_QUERY_ACCEPT)
        http = self._open_http()
        with (
            translated(_REQUESTING),
            http.stream(
                "POST", self._endpoint_url, **call.request, **content
            ) as response,
            reading_body(response),
        ):
            response.read()
        return _parse_query_response(response, result_type, slot_readers, self._models)

    @contextmanager
    def subscribe[T: pydantic.BaseModel](
        self,
        result_type: type[T],
        query: str,
        *,
        variables: dict[str, Any],
        options: GQLOperationOptions,
        slot_readers: SlotReaders | None = None,
    ) -> Generator[Generator[T]]:
        payload = _subscription_payload(query, variables)
        call = self._defaults.call(options)
        match self._subscription_protocol:
            case "graphql-sse":
                with graphql_sse_subscribe(
                    self._open_http(),
                    self._endpoint_url,
                    payload,
                    call=call,
                    result_type=result_type,
                    slot_readers=slot_readers,
                    models=self._models,
                ) as stream:
                    yield stream
            case "graphql-transport-ws":
                url = str(ws_url(self._endpoint_url))
                # The sync session reuses the query client, so its default
                # headers and cookies already apply; the async client has to
                # rebuild them because its websocket transport differs from
                # its HTTP one.
                with ExitStack() as stack:
                    with translated(_OPENING_WS):
                        ws = stack.enter_context(
                            WebSocketClient(
                                self._open_http(), session_class=HangingUpSession
                            ).connect(
                                url,
                                subprotocols=["graphql-transport-ws"],
                                **call.request,
                            )
                        )
                    yield graphql_ws_subscribe(
                        ws,
                        result_type,
                        payload,
                        call.limits,
                        slot_readers,
                        self._models,
                    )

    def _open_http(self) -> httpx2.Client:
        if not self._finalizer.alive:
            raise RuntimeError(_CLOSED)
        return self._http

    # Final and idempotent: the finalizer runs once, whoever runs it first.
    def close(self) -> None:
        self._finalizer()


# An exception as the caller is to see it once the task groups are done: `own`
# as it is, a failure of a background task of the session translated, and a
# group only where several failed on their own.
def _surfaced(
    exc: BaseException, own: BaseException | None, broken: type[TransportError]
) -> BaseException:
    if exc is own:
        return exc
    if not isinstance(exc, BaseExceptionGroup):
        background = own_error(
            exc, "The WebSocket session", broken=broken, status_code=None
        )
        if background is None:
            return exc
        background.__cause__ = exc
        return background
    # typeshed declares `exceptions` through a Self-bound TypeVar, which
    # pyright widens to `… | Unknown` for a group of `BaseException`.
    nested: tuple[BaseException, ...] = exc.exceptions
    members = [_surfaced(member, own, broken) for member in nested]
    return members[0] if len(members) == 1 else exc.derive(members)


_adapter_cache: dict[type[object], pydantic.TypeAdapter[object]] = {}

# Recursive sum of values walk() understands structurally. Anything outside
# this set is delegated to a pydantic TypeAdapter in `walk`.
type _Walkable = (
    bool
    | int
    | float
    | str
    | FileVar
    | pydantic.BaseModel
    | list[object]
    | tuple[object, ...]
    | dict[str, object]
    | None
)

_WALKABLE_TYPES: tuple[type[object], ...] = (
    type(None),
    bool,
    int,
    float,
    str,
    FileVar,
    pydantic.BaseModel,
    list,
    tuple,
    dict,
)


def _is_walkable(obj: object) -> TypeIs[_Walkable]:
    return isinstance(obj, _WALKABLE_TYPES)


_SECRET_TYPES = (pydantic.SecretStr, pydantic.SecretBytes, pydantic.Secret)


def _revealed(obj: object) -> object:
    # A secret masks itself in every pydantic dump, `mode="json"` included;
    # the request is the one place its value goes out.
    if isinstance(obj, _SECRET_TYPES):
        return _revealed(obj.get_secret_value())
    return obj


def serialize_variables(
    variables: Mapping[str, object],
) -> tuple[dict[str, Any], dict[str, FileVar]]:
    files: dict[str, FileVar] = {}

    def walk(path: str, value: object) -> object:
        obj = _revealed(value)
        if _is_walkable(obj):
            return _walk_known(path, obj)
        tp = type(obj)
        if tp not in _adapter_cache:
            _adapter_cache[tp] = pydantic.TypeAdapter(tp)
        # pydantic `dump_python` is typed as Any
        return _adapter_cache[tp].dump_python(obj, mode="json")  # pyright: ignore[reportAny]

    def _walk_known(path: str, obj: _Walkable) -> object:
        match obj:
            case FileVar():
                files[path] = obj
                return None
            case None | str() | bool() | int() | float():
                return obj
            case list() | tuple():
                return [walk(f"{path}.{i}", v) for i, v in enumerate(obj)]
            case dict():
                return {k: walk(f"{path}.{k}", v) for k, v in obj.items()}
            case pydantic.BaseModel():
                dumped = obj.model_dump(
                    mode="python", by_alias=True, exclude_unset=True
                )
                return walk(path, dumped)

    # walk preserves dicts as dicts and the input is a str-keyed dict, so the
    # top-level result has the same shape — but `walk`'s return type is
    # `object` because nested branches can produce primitives. Pin it here
    # rather than route every recursive return through a generic.
    serialized: dict[str, object] = walk("variables", dict(variables))  # pyright: ignore[reportAssignmentType]
    return serialized, files
