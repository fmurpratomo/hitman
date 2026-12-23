import json
from base64 import b64encode

import pytest

from hitman.core.models import KeyValue
from hitman.core.postman_import import PostmanParseError, parse_collection
from hitman.core.store import Store


def collection(*items, name="Shop", **extra):
    schema = "https://schema.getpostman.com/json/collection/v2.1.0/collection.json"
    return {"info": {"name": name, "schema": schema}, "item": list(items), **extra}


def entry(name="Call", url="https://x.test/a", method="GET", **request):
    return {"name": name, "request": {"method": method, "url": url, **request}}


def parse(*items, **extra):
    return parse_collection(json.dumps(collection(*items, **extra)))


def only(*items, **extra):
    """The single request of a one-request collection."""
    (found,) = parse(*items, **extra).requests
    return found.request


def pairs(rows):
    return [(row.key, row.value) for row in rows]


def raw_body(text, language=None):
    body = {"mode": "raw", "raw": text}
    if language:
        body["options"] = {"raw": {"language": language}}
    return body


# --- structure ----------------------------------------------------------


def test_reads_the_name_and_each_request():
    parsed = parse(entry("List"), entry("Create", method="post"))
    assert parsed.name == "Shop"
    assert [(r.name, r.request.method) for r in parsed.requests] == [
        ("List", "GET"), ("Create", "POST"),
    ]
    assert parsed.warnings == []


def test_nested_folders_become_one_label():
    parsed = parse(
        entry("Top"),
        {"name": "Users", "item": [entry("A"), {"name": "Admin", "item": [entry("B")]}]},
    )
    assert [r.folder for r in parsed.requests] == ["", "Users", "Users / Admin"]


def test_a_request_may_be_only_a_url():
    assert only({"name": "Ping", "request": "https://x.test/ping?a=1"}).url == "https://x.test/ping"


def test_an_unnamed_request_is_called_by_its_url():
    (found,) = parse({"request": {"url": "https://x.test/a"}}).requests
    assert found.name == "https://x.test/a"


def test_accepts_the_api_wrapper_and_a_byte_order_mark():
    data = json.dumps({"collection": collection(entry())}).encode("utf-8-sig")
    assert len(parse_collection(data).requests) == 1


@pytest.mark.parametrize(
    ("data", "message"),
    [
        ("not json", "not valid JSON"),
        (b"\xff\xfe\xfd\x00\x81", "JSON"),
        ("[]", "not a Postman collection"),
        ('{"openapi": "3.0.0"}', "not a Postman collection"),
        ('{"name": "Old", "requests": []}', "v2.1"),
        ('{"name": "Local", "values": []}', "environment"),
        (json.dumps(collection()), "no requests"),
        ("[" * 200_000, "JSON|nested"),
    ],
)
def test_a_file_it_cannot_read_says_why(data, message):
    with pytest.raises(PostmanParseError, match=message):
        parse_collection(data)


@pytest.mark.parametrize(
    "item",
    [None, 3, {}, {"name": "x", "request": None}, entry(url="http://[oops")],
)
def test_a_broken_entry_does_not_lose_the_others(item):
    assert [r.name for r in parse(item, entry("Good")).requests] == ["Good"]


# --- url ----------------------------------------------------------------


def test_url_is_built_from_parts_when_raw_is_missing():
    request = only(entry(url={
        "protocol": "https", "host": ["api", "x", "test"], "port": "8443",
        "path": ["v1", "users"], "query": [{"key": "page", "value": "2"}],
    }))
    assert request.url == "https://api.x.test:8443/v1/users"
    assert pairs(request.params) == [("page", "2")]


def test_query_rows_are_not_counted_twice():
    request = only(entry(url={
        "raw": "{{base_url}}/users?page=2", "query": [{"key": "page", "value": "2"}],
    }))
    assert request.url == "{{base_url}}/users"
    assert pairs(request.params) == [("page", "2")]


def test_an_escaped_query_value_is_not_escaped_again():
    url = "https://x.test/a?q=a%20b"
    request = only(entry(url={"raw": url, "query": [{"key": "q", "value": "a%20b"}]}))
    assert request.full_url() == "https://x.test/a?q=a+b"


def test_path_variables_are_filled_in_or_become_placeholders():
    request = only(entry(url={
        "raw": "http://localhost:3000/users/:id/posts/:post",
        "variable": [{"key": "id", "value": "7"}, {"key": "post", "value": ""}],
    }))
    assert request.url == "http://localhost:3000/users/7/posts/{{post}}"


def test_switched_off_rows_are_left_out_and_reported():
    parsed = parse(entry("List", url={
        "raw": "https://x.test/a",
        "query": [{"key": "debug", "value": "1", "disabled": True}],
    }))
    assert parsed.requests[0].request.params == []
    assert "switched off" in parsed.warnings[0]
    assert "List" in parsed.warnings[0]


# --- headers and body ---------------------------------------------------


@pytest.mark.parametrize("header", [[{"key": "X-Key", "value": "abc"}], "X-Key: abc\n"])
def test_headers_may_be_rows_or_a_block_of_text(header):
    assert pairs(only(entry(header=header)).headers) == [("X-Key", "abc")]


def test_a_json_body_is_json():
    request = only(entry(method="POST", body=raw_body('{"a": 1}', "json")))
    assert (request.body_type, request.body) == ("json", '{"a": 1}')
    assert request.find_header("content-type") == "application/json"


def test_a_json_header_wins_over_the_language():
    header = [{"key": "Content-Type", "value": "application/vnd.api+json"}]
    request = only(entry(method="POST", header=header, body=raw_body("{}", "text")))
    assert request.body_type == "json"
    assert request.find_header("content-type") == "application/vnd.api+json"


@pytest.mark.parametrize(
    ("language", "expected"), [("xml", "application/xml"), (None, "text/plain")]
)
def test_a_raw_body_gets_the_content_type_postman_would_send(language, expected):
    request = only(entry(method="POST", body=raw_body("<a/>", language)))
    assert request.body_type == "raw"
    assert request.find_header("content-type") == expected


def test_an_empty_raw_body_is_no_body():
    request = only(entry(body=raw_body("", "json")))
    assert request.body_type == "none"
    assert request.headers == []


def test_urlencoded_becomes_a_form():
    body = {"mode": "urlencoded", "urlencoded": [{"key": "user", "value": "ann"}]}
    request = only(entry(method="POST", body=body))
    assert request.body_type == "form"
    assert pairs(request.form_fields) == [("user", "ann")]


def test_form_data_is_converted_and_its_files_reported():
    parsed = parse(entry(
        "Upload", method="POST",
        header=[{"key": "Content-Type", "value": "multipart/form-data"}],
        body={"mode": "formdata", "formdata": [
            {"key": "title", "value": "Cat", "type": "text"},
            {"key": "photo", "type": "file", "src": "/tmp/cat.png"},
        ]},
    ))
    request = parsed.requests[0].request
    assert pairs(request.form_fields) == [("title", "Cat")]
    assert request.find_header("content-type") == "application/x-www-form-urlencoded"
    assert any("file uploads" in line for line in parsed.warnings)
    assert any("multipart" in line for line in parsed.warnings)


def test_graphql_becomes_a_json_body():
    body = {"mode": "graphql", "graphql": {"query": "{ me { id } }", "variables": '{"a": 1}'}}
    request = only(entry(method="POST", body=body))
    assert request.body_type == "json"
    assert json.loads(request.body) == {"query": "{ me { id } }", "variables": {"a": 1}}


# --- auth ---------------------------------------------------------------


def rows(**values):
    return [{"key": key, "value": value, "type": "string"} for key, value in values.items()]


BEARER = {"type": "bearer", "bearer": rows(token="{{token}}")}


def test_auth_is_inherited_until_something_overrides_it():
    parsed = parse(
        entry("Inherits"),
        entry("Public", auth={"type": "noauth"}),
        {"name": "Folder", "auth": {"type": "bearer", "bearer": {"token": "folder"}},
         "item": [entry("Nested")]},
        auth=BEARER,
    )
    assert [r.request.find_header("authorization") for r in parsed.requests] == [
        "Bearer {{token}}", None, "Bearer folder",
    ]


def test_auth_replaces_a_header_typed_by_hand():
    header = [{"key": "authorization", "value": "old"}]
    assert pairs(only(entry(header=header, auth=BEARER)).headers) == [
        ("Authorization", "Bearer {{token}}")
    ]


def test_basic_auth_is_encoded():
    auth = {"type": "basic", "basic": rows(username="ann", password="pw")}
    expected = "Basic " + b64encode(b"ann:pw").decode()
    assert only(entry(auth=auth)).find_header("authorization") == expected


def test_basic_auth_with_variables_is_reported_not_sent_broken():
    auth = {"type": "basic", "basic": rows(username="{{user}}", password="pw")}
    parsed = parse(entry(auth=auth))
    assert parsed.requests[0].request.headers == []
    assert "Basic auth" in parsed.warnings[0]


@pytest.mark.parametrize(
    ("place", "headers", "params"),
    [("header", [("X-Key", "k")], []), ("query", [], [("X-Key", "k")])],
)
def test_an_api_key_goes_where_it_says(place, headers, params):
    auth = {"type": "apikey", "apikey": rows(key="X-Key", value="k") + rows(**{"in": place})}
    request = only(entry(auth=auth))
    assert (pairs(request.headers), pairs(request.params)) == (headers, params)


def test_unsupported_auth_is_reported():
    assert "awsv4" in parse(entry(auth={"type": "awsv4", "awsv4": []})).warnings[0]


# --- everything else ----------------------------------------------------


def test_request_settings_carry_over():
    item = {**entry(), "protocolProfileBehavior": {"followRedirects": False, "strictSSL": False}}
    request = only(item)
    assert (request.follow_redirects, request.verify_tls) == (False, False)
    assert only(entry()).follow_redirects is True


def test_collection_variables_are_read():
    parsed = parse(entry(), variable=[
        {"key": "base_url", "value": "https://x.test"},
        {"key": "retries", "value": 3},
        {"key": "off", "value": "", "disabled": True},
        {"key": "", "value": "nameless"},
    ])
    assert parsed.variables == [
        KeyValue("base_url", "https://x.test"), KeyValue("retries", "3"),
        KeyValue("off", "", False),
    ]


def test_variables_it_cannot_fill_in_are_named():
    parsed = parse(
        entry(url="https://x.test/{{$guid}}/{{fine}}"),
        variable=[{"key": "url", "value": "{{host}}/v1"}],
    )
    assert any("{{$guid}}" in line and "fine" not in line for line in parsed.warnings)
    assert any("refer to other variables" in line for line in parsed.warnings)


def test_scripts_are_reported_once_for_the_whole_collection():
    script = [{"listen": "test", "script": {"exec": ["pm.test('x')"]}}]
    empty = [{"listen": "test", "script": {"exec": [""]}}]
    items = [{**entry(f"R{n}"), "event": script} for n in range(5)]
    parsed = parse(*items, {**entry("Quiet"), "event": empty})
    (line,) = parsed.warnings
    assert "R0, R1, R2 and 2 more" in line


# --- storing it ---------------------------------------------------------


@pytest.fixture
def store(tmp_path):
    store = Store(tmp_path / "test.db")
    yield store
    store.close()


def test_importing_files_requests_under_the_collection(store):
    parsed = parse(entry("Top"), {"name": "Users", "item": [entry("A")]})
    assert store.import_collection(parsed) == ("Shop", None)
    assert [(r.folder, r.name) for r in store.list_requests()] == [
        ("Shop", "Top"), ("Shop / Users", "A"),
    ]
    assert store.list_environments() == []


def test_importing_twice_keeps_the_copies_apart(store):
    # Only a subfolder, so the bare label is never itself a stored folder.
    parsed = parse({"name": "Users", "item": [entry("A")]}, variable=[{"key": "a", "value": "1"}])
    labels = [store.import_collection(parsed)[0] for _ in range(3)]
    assert labels == ["Shop", "Shop (2)", "Shop (3)"]
    assert [env.name for env in store.list_environments()] == labels


def test_a_failed_import_leaves_nothing_behind(store):
    parsed = parse(entry("A"), entry("B"), variable=[{"key": "a", "value": "1"}])
    parsed.requests[1].name = None  # violates NOT NULL
    with pytest.raises(Exception, match="NOT NULL"):
        store.import_collection(parsed)
    assert store.list_requests() == []
    assert store.save_request("Still works", parsed.requests[0].request) > 0
