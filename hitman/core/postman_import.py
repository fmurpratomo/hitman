"""Convert an exported Postman collection (v2.0 or v2.1) into requests.

The file is data and stays data: a collection can carry JavaScript in its
``event`` blocks, and none of it is run or stored. The import says so instead.

Whatever Postman can express and Hitman cannot is reported rather than dropped
in silence. The reports are grouped by *kind* of loss, because a collection
holds hundreds of requests and one line each would be unreadable.
"""

from __future__ import annotations

import json
import re
from base64 import b64encode
from dataclasses import dataclass, field
from urllib.parse import parse_qsl, unquote_plus

from hitman.core.models import KeyValue, Request, normalize
from hitman.core.variables import PLACEHOLDER, find_names

# Hitman's folders are one flat level, so a nested Postman folder becomes a
# single label that spells out its path.
FOLDER_SEPARATOR = " / "

# How many request names a warning lists before it only counts the rest.
NAMES_SHOWN = 3

# The Content-Type Postman adds by itself for each raw-body language. JSON is
# absent because Hitman's own "json" body type implies it.
_RAW_CONTENT_TYPE = {
    "text": "text/plain",
    "xml": "application/xml",
    "html": "text/html",
    "javascript": "application/javascript",
}

_ANY_PLACEHOLDER = re.compile(r"\{\{[^{}]*\}\}")

_DISABLED = "Left out params, headers or fields that were switched off in Postman"
_SCRIPTS = "Left out scripts, which Hitman does not run. Add checks in the Tests tab instead"
_MULTIPART = "Converted form-data to a URL-encoded form, because Hitman does not send multipart"
_FILES = "Left out file uploads, which are not supported yet"
_BASIC_VARIABLES = (
    "Left out Basic auth that uses variables, because it has to be encoded before they"
    " are filled in. Add the Authorization header by hand"
)
_OAUTH_TOKEN = "Left out OAuth 2.0 auth, because the file holds no access token"


class PostmanParseError(ValueError):
    """The file is not a collection this module can read."""


@dataclass
class ImportedRequest:
    name: str
    folder: str  # path inside the collection, "" for its top level
    request: Request


@dataclass
class ParsedCollection:
    name: str
    requests: list[ImportedRequest] = field(default_factory=list)
    variables: list[KeyValue] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


class _Notes:
    """What was lost, and which requests lost it."""

    def __init__(self) -> None:
        self._names: dict[str, list[str]] = {}

    def add(self, message: str, name: str) -> None:
        names = self._names.setdefault(message, [])
        if name not in names:
            names.append(name)

    def lines(self) -> list[str]:
        lines = []
        for message, names in self._names.items():
            shown = ", ".join(names[:NAMES_SHOWN])
            rest = len(names) - NAMES_SHOWN
            lines.append(f"{message}: {shown}{f' and {rest} more' if rest > 0 else ''}.")
        return lines


@dataclass
class _Inherited:
    """What a folder passes down to everything inside it."""

    path: tuple[str, ...] = ()
    auth: dict | None = None
    behavior: dict = field(default_factory=dict)

    def inside(self, node: dict, path: tuple[str, ...]) -> _Inherited:
        return _Inherited(
            path=path,
            auth=_auth_of(node) or self.auth,
            behavior={**self.behavior, **_dict(node.get("protocolProfileBehavior"))},
        )


# --- reading loosely typed JSON -----------------------------------------


def _dict(value) -> dict:
    return value if isinstance(value, dict) else {}


def _dicts(value) -> list[dict]:
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []


def _text(value) -> str:
    """Any JSON value as the string Postman would show for it."""
    if value is None:
        return ""
    if not isinstance(value, str):
        value = json.dumps(value, ensure_ascii=False)
    # JSON can escape half a surrogate pair, which neither SQLite nor an HTTP
    # request can encode.
    return value.encode("utf-8", "replace").decode("utf-8")


def _rows(items, notes: _Notes, name: str) -> list[KeyValue]:
    """Enabled key/value rows. Disabled ones are noted, since saving drops them."""
    rows = []
    for item in _dicts(items):
        key = _text(item.get("key")).strip()
        if not key:
            continue
        if item.get("disabled"):
            notes.add(_DISABLED, name)
            continue
        rows.append(KeyValue(key, _text(item.get("value"))))
    return rows


# --- the parts of a request ---------------------------------------------


def _joined(value, separator: str) -> str:
    """A host or path, which Postman writes as a string or a list of segments."""
    if not isinstance(value, list):
        return _text(value)
    return separator.join(
        _text(part.get("value") if isinstance(part, dict) else part) for part in value
    )


def _raw_url(url: dict) -> str:
    """The URL as text. ``raw`` is optional in the schema, so it may need building."""
    if url.get("raw"):
        return _text(url["raw"])
    protocol = _text(url.get("protocol")).rstrip(":/")
    port = _text(url.get("port"))
    path = _joined(url.get("path"), "/").lstrip("/")
    return (
        (f"{protocol}://" if protocol else "")
        + _joined(url.get("host"), ".")
        + (f":{port}" if port else "")
        + (f"/{path}" if path else "")
    )


def _fill_path_variables(base: str, variables) -> str:
    """Replace ``/:id`` with its value, or with ``{{id}}`` when it has none.

    Hitman has no path variables. A placeholder is the closest thing it does
    have, and an unset one is named in the response pane.
    """
    values = {
        _text(item.get("key")): _text(item.get("value"))
        for item in _dicts(variables)
        if item.get("key")
    }

    def swap(match: re.Match[str]) -> str:
        name = match.group(1)
        if name not in values:
            return match.group(0)
        placeholder = "{{" + name + "}}"
        usable = PLACEHOLDER.fullmatch(placeholder)
        return "/" + (values[name] or (placeholder if usable else f":{name}"))

    return re.sub(r"/:([^/]+)(?=/|$)", swap, base)


def _apply_url(request: Request, url, notes: _Notes, name: str) -> None:
    details = _dict(url)
    raw = (_raw_url(details) if details else _text(url)).strip()
    rest, hash_mark, fragment = raw.partition("#")
    base, _, query = rest.partition("?")

    request.url = _fill_path_variables(base, details.get("variable")) + hash_mark + fragment
    if details.get("query"):
        # Postman stores a query as it was typed, percent-escapes included,
        # while Hitman escapes when it sends. Unescaping here is what keeps
        # "%20" from going out as "%2520".
        request.params = [
            KeyValue(unquote_plus(row.key), unquote_plus(row.value))
            for row in _rows(details["query"], notes, name)
        ]
    else:
        request.params = [
            KeyValue(key, value) for key, value in parse_qsl(query, keep_blank_values=True)
        ]


def _apply_headers(request: Request, headers, notes: _Notes, name: str) -> None:
    if isinstance(headers, str):  # the schema also allows one raw block
        pairs = (line.partition(":") for line in _text(headers).splitlines())
        rows = [KeyValue(key.strip(), value) for key, _, value in pairs if key.strip()]
    else:
        rows = _rows(headers, notes, name)
    request.headers = [KeyValue(row.key, " ".join(row.value.split("\n")).strip()) for row in rows]


def _set_header(request: Request, key: str, value: str) -> None:
    _drop_header(request, key)
    request.headers.append(KeyValue(key, value))


def _drop_header(request: Request, key: str) -> None:
    request.headers = [row for row in request.headers if row.key.lower() != key.lower()]


def _graphql_body(graphql: dict) -> str:
    query = json.dumps(_text(graphql.get("query")), ensure_ascii=False)
    variables = graphql.get("variables")
    # Kept as text, not re-serialised: it is a JSON document the user typed,
    # and one holding a bare {{placeholder}} is not valid JSON until it is sent.
    text = _text(variables).strip() or "{}"
    return f'{{\n  "query": {query},\n  "variables": {text}\n}}'


def _apply_body(request: Request, body: dict, notes: _Notes, name: str) -> None:
    if not body or body.get("disabled"):
        return
    mode = body.get("mode")

    if mode == "raw":
        text = _text(body.get("raw"))
        if not text.strip():
            return  # Postman exports an empty raw body on requests that have none
        request.body = text
        language = _text(_dict(_dict(body.get("options")).get("raw")).get("language"))
        explicit = request.find_header("content-type")
        if "json" in (explicit.lower() if explicit is not None else language):
            request.body_type = "json"
            return
        request.body_type = "raw"
        if explicit is None:
            _set_header(
                request, "Content-Type", _RAW_CONTENT_TYPE.get(language, _RAW_CONTENT_TYPE["text"])
            )

    elif mode == "urlencoded":
        fields = body.get("urlencoded")
        if isinstance(fields, str):
            rows = [KeyValue(k, v) for k, v in parse_qsl(fields, keep_blank_values=True)]
        else:
            rows = _rows(fields, notes, name)
        if rows:
            request.body_type = "form"
            request.form_fields = rows

    elif mode == "formdata":
        fields = _dicts(body.get("formdata"))
        texts = [item for item in fields if item.get("type") != "file"]
        if any(item.get("type") == "file" and not item.get("disabled") for item in fields):
            notes.add(_FILES, name)
        rows = _rows(texts, notes, name)
        if rows:
            request.body_type = "form"
            request.form_fields = rows
            notes.add(_MULTIPART, name)
        # A multipart header on a URL-encoded body would make it unreadable.
        if "multipart" in (request.find_header("content-type") or "").lower():
            _drop_header(request, "Content-Type")

    elif mode == "graphql":
        request.body_type = "json"
        request.body = _graphql_body(_dict(body.get("graphql")))

    elif mode == "file":
        notes.add(_FILES, name)


def _auth_of(node: dict) -> dict | None:
    """A node's own auth, or None when it inherits. "noauth" is not inheriting."""
    auth = node.get("auth")
    return auth if isinstance(auth, dict) and auth.get("type") else None


def _apply_auth(request: Request, auth: dict | None, notes: _Notes, name: str) -> None:
    """Spell the auth helper out as the header or param it would have produced.

    As in Postman, the helper wins over an Authorization header typed by hand,
    and a helper with nothing filled in does nothing.
    """
    if auth is None or auth["type"] == "noauth":
        return
    kind = _text(auth["type"])
    settings = auth.get(kind)
    if isinstance(settings, list):  # v2.1 writes rows, v2.0 a plain object
        settings = {_text(item.get("key")): item.get("value") for item in _dicts(settings)}
    values = {key: _text(value) for key, value in _dict(settings).items()}

    if kind == "bearer":
        if values.get("token"):
            _set_header(request, "Authorization", f"Bearer {values['token']}")

    elif kind == "basic":
        pair = f"{values.get('username', '')}:{values.get('password', '')}"
        if find_names(pair):
            notes.add(_BASIC_VARIABLES, name)
        elif pair != ":":
            encoded = b64encode(pair.encode("utf-8")).decode("ascii")
            _set_header(request, "Authorization", f"Basic {encoded}")

    elif kind == "apikey":
        key, value = values.get("key", "").strip(), values.get("value", "")
        if key and values.get("in") == "query":
            request.params = [row for row in request.params if row.key != key]
            request.params.append(KeyValue(key, value))
        elif key:
            _set_header(request, key, value)

    elif kind == "oauth2":
        token = values.get("accessToken")
        if not token:
            notes.add(_OAUTH_TOKEN, name)
        elif values.get("addTokenTo") == "queryParams":
            request.params.append(KeyValue("access_token", token))
        else:
            prefix = values.get("headerPrefix", "Bearer").strip()
            _set_header(request, "Authorization", f"{prefix} {token}".strip())

    else:
        notes.add(f"Left out {kind} auth, which is not supported", name)


# --- walking the collection ---------------------------------------------


def _has_script(node: dict) -> bool:
    for event in _dicts(node.get("event")):
        code = _dict(event.get("script")).get("exec")
        if _joined(code, "\n").strip():
            return True
    return False


def _note_placeholders(request: Request, notes: _Notes) -> None:
    """Flag ``{{$guid}}`` and any other name Hitman would send as written."""
    rows = request.params + request.headers + request.form_fields
    text = "\n".join([request.url, request.body, *(f"{row.key}\n{row.value}" for row in rows)])
    for found in _ANY_PLACEHOLDER.findall(text):
        if not PLACEHOLDER.fullmatch(found):
            notes.add("Hitman cannot fill in these variables and sends them as written", found)


def _convert(name: str, item: dict, inherited: _Inherited, notes: _Notes) -> Request:
    details = item["request"]
    if not isinstance(details, dict):  # shorthand: a request that is only a URL
        details = {"url": details}

    behavior = {**inherited.behavior, **_dict(item.get("protocolProfileBehavior"))}
    request = Request(
        method=_text(details.get("method")).strip().upper() or "GET",
        follow_redirects=behavior.get("followRedirects") is not False,
        verify_tls=behavior.get("strictSSL") is not False,
    )
    _apply_url(request, details.get("url"), notes, name)
    _apply_headers(request, details.get("header"), notes, name)
    _apply_body(request, _dict(details.get("body")), notes, name)
    _apply_auth(request, _auth_of(details) or inherited.auth, notes, name)
    _note_placeholders(request, notes)
    return normalize(request)


def _walk(
    items, inherited: _Inherited, notes: _Notes, found: list[ImportedRequest]
) -> None:
    for item in _dicts(items):
        name = _text(item.get("name")).strip()

        if isinstance(item.get("item"), list):
            name = name or "Untitled folder"
            if _has_script(item):
                notes.add(_SCRIPTS, name)
            _walk(item["item"], inherited.inside(item, (*inherited.path, name)), notes, found)
            continue

        if not item.get("request"):
            notes.add("Skipped entries with no request in them", name or "Untitled")
            continue

        try:
            request = _convert(name or "Untitled", item, inherited, notes)
        except ValueError:  # urlsplit, on something like http://[oops
            notes.add("Skipped requests whose URL cannot be read", name or "Untitled")
            continue
        if _has_script(item):
            notes.add(_SCRIPTS, name or request.url)
        found.append(
            ImportedRequest(
                name=name or request.url or "Untitled",
                folder=FOLDER_SEPARATOR.join(inherited.path),
                request=request,
            )
        )


def _load(data: str | bytes) -> dict:
    """The collection object, or an error that says what the file really is."""
    try:
        document = json.loads(data)
    except json.JSONDecodeError as exc:
        raise PostmanParseError(
            f"This file is not valid JSON (line {exc.lineno}, column {exc.colno})."
        ) from None
    except ValueError:  # bytes in no encoding JSON allows
        raise PostmanParseError("This file is not a JSON text file.") from None

    document = _dict(document)
    # Postman's API wraps the same object in a "collection" key.
    collection = _dict(document.get("collection")) or document

    if isinstance(collection.get("item"), list):
        return collection
    if isinstance(collection.get("requests"), list):
        raise PostmanParseError(
            "This is an old Postman v1 collection. Export it from Postman again as"
            " Collection v2.1."
        )
    if isinstance(collection.get("values"), list):
        raise PostmanParseError(
            "This is a Postman environment, not a collection. Add its variables with"
            " the New button beside Env."
        )
    raise PostmanParseError("This is not a Postman collection: it has no list of requests.")


def parse_collection(data: str | bytes) -> ParsedCollection:
    try:
        collection = _load(data)
        name = _text(_dict(collection.get("info")).get("name")).strip() or "Imported collection"
        notes = _Notes()
        if _has_script(collection):
            notes.add(_SCRIPTS, name)
        found: list[ImportedRequest] = []
        _walk(collection["item"], _Inherited().inside(collection, ()), notes, found)
    except RecursionError:
        raise PostmanParseError("This file is nested too deeply to read.") from None

    if not found:
        raise PostmanParseError(f"The collection {name} has no requests to import.")

    variables = [
        # Older exports name a variable with "id" rather than "key".
        KeyValue(
            _text(item.get("key") or item.get("id")).strip(),
            _text(item.get("value")),
            not item.get("disabled"),
        )
        for item in _dicts(collection.get("variable"))
    ]
    variables = [row for row in variables if row.key]
    for row in variables:
        if row.enabled and find_names(row.value):
            notes.add(
                "These variables refer to other variables, which Hitman does not follow."
                " Write their values out in full",
                row.key,
            )

    return ParsedCollection(name=name, requests=found, variables=variables, warnings=notes.lines())
