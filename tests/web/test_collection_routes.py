import json

from hitman.core.models import KeyValue, Request


def upload(client, document):
    data = document if isinstance(document, bytes) else json.dumps(document).encode()
    return client.post(
        "/collections/import", files={"file": ("shop.json", data, "application/json")}
    )


def shop(base_url="https://x.test", **extra):
    return {
        "info": {"name": "Shop"},
        "item": [
            {"name": "Users", "item": [
                {"name": "List users", "request": {"method": "GET", "url": "{{base_url}}/json"}},
            ]},
        ],
        "variable": [{"key": "base_url", "value": base_url}],
        **extra,
    }


def test_the_saved_tab_offers_the_import(client):
    page = client.get("/").text
    assert 'data-url="/collections/import"' in page
    assert 'id="collection-dialog"' in page
    assert 'type="file"' in client.get("/collections/import").text


def test_importing_refreshes_the_sidebar_and_environments(client, app):
    reply = upload(client, shop())
    assert reply.status_code == 200
    assert "Saved 1 request under" in reply.text
    assert 'data-oob="#sidebar"' in reply.text
    assert "Shop / Users" in reply.text
    assert "List users" in reply.text
    assert app.state.store.active_environment().name == "Shop"


def test_an_imported_request_can_be_sent(client, base_form, fixture_server, app):
    upload(client, shop(fixture_server))
    (saved,) = app.state.store.list_requests()
    assert "{{base_url}}/json" in client.get(f"/requests/{saved.id}").text
    reply = client.post("/send", data={**base_form, "url": saved.request.url})
    assert "hello" in reply.text


def test_importing_does_not_switch_an_environment_in_use(client, app):
    store = app.state.store
    store.set_active_environment(store.save_environment("Prod", [KeyValue("a", "1")]))
    reply = upload(client, shop())
    assert store.active_environment().name == "Prod"
    assert "not active" in reply.text


def test_a_bad_file_keeps_the_dialog_and_saves_nothing(client, app):
    reply = upload(client, b"nope")
    assert "not valid JSON" in reply.text
    assert 'id="collection-form"' in reply.text
    assert app.state.store.list_requests() == []


def test_no_file_chosen(client):
    assert "Choose a collection file" in upload(client, b"").text
    assert "Choose a collection file" in client.post("/collections/import").text


def test_names_from_the_file_are_escaped(client):
    hostile = "<script>alert(1)</script>"
    document = shop(info={"name": hostile}, event=[{"script": {"exec": "x"}}])
    document["item"][0]["item"][0]["name"] = hostile
    reply = upload(client, document)
    assert "Saved 1 request" in reply.text
    assert hostile not in reply.text


def test_a_file_larger_than_a_form_field_may_be(client):
    document = shop()
    document["item"][0]["item"][0]["response"] = [{"body": "x" * 3_000_000}]
    assert "Saved 1 request" in upload(client, document).text


def test_the_builder_keeps_a_verb_it_does_not_list(client, app):
    saved_id = app.state.store.save_request("Purge", Request(method="PURGE", url="http://x.test/"))
    page = client.get(f"/requests/{saved_id}").text
    assert '<option value="PURGE" selected>' in page
