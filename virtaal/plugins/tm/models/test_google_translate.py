#
# Copyright (C) Virtaal contributors.
#
# This file is part of Virtaal. It is distributed under the GPL2 or
# later license. See the LICENSE file for a copy of the license and
# the AUTHORS.md file for copyright and authorship information.

import json
from types import SimpleNamespace

from gi.repository import GObject

from virtaal.plugins.tm._testhelpers import FakeHTTPClient, fake_controller
from virtaal.plugins.tm.models import google_translate
from virtaal.plugins.tm.models.google_translate import TMModel


def _model():
    model = TMModel.__new__(TMModel)
    GObject.GObject.__init__(model)
    model.source_lang = 'en'
    model.target_lang = 'af'
    model.cache = {}
    model._languages = {'en', 'af'}
    model.config = {'api_key': 'test-key'}
    return model


# __init__(): with an API key configured, the languages-list request
# must actually build from languages_url (url_getlanguages doesn't
# exist - a plain AttributeError on every real launch with a key set).


def test_init_builds_the_languages_request_from_languages_url(monkeypatch):
    monkeypatch.setattr(google_translate, 'HTTPClient', FakeHTTPClient)
    monkeypatch.setattr(
        TMModel, 'load_config', lambda self: setattr(self, 'config', {'api_key': 'test-key'})
    )

    model = TMModel('google_translate', fake_controller())

    assert len(model.client.added) == 1
    assert model.client.added[0].url == model.languages_url % {'key': 'test-key'}


# _disable_all()


def test_disable_all_clears_the_language_set():
    model = _model()

    model._disable_all('some reason')

    assert model._languages == set()


# query()


def test_query_posts_a_source_over_googles_url_limit():
    # Google's Terms of Service caps the whole URL at 2000 characters, and
    # a long unit was never shown (#4896).
    added = []
    model = _model()
    model.client = SimpleNamespace(add=added.append)
    emitted = []
    model.connect('match-found', lambda m, q, r: emitted.append((q, r[0]['target'])))
    short, long = 'x' * 100, 'é' * 1000

    model.query(None, SimpleNamespace(source=short))
    model.query(None, SimpleNamespace(source=long))

    assert [r.url for r in added][0].startswith('https://www.googleapis.com/')
    assert len(added[0].url) < 2000 and 'q=' in added[0].url
    assert added[1].url == model.batch_url % {'key': 'test-key'}
    assert json.loads(added[1].data)['q'] == [long]
    reply = {'data': {'translations': [{'translatedText': 'lank'}]}}
    added[1].emit('http-success', json.dumps(reply))
    assert emitted == [(long, 'lank')]


def test_query_sends_nothing_for_a_source_over_googles_request_limit(monkeypatch):
    monkeypatch.setattr(TMModel, 'MAX_CHARS', 3000)
    added = []
    model = _model()
    model.client = SimpleNamespace(add=added.append)

    model.query(None, SimpleNamespace(source='word ' * 700))

    assert added == []


def test_query_translates_language_codes_before_checking_support():
    model = _model()
    model._languages = {'iw', 'af'}  # Google's own code for Hebrew
    model.source_lang = 'he'
    model.client = SimpleNamespace(add=lambda req: None)

    model.query(None, SimpleNamespace(source='hello'))  # must not raise (he -> iw is supported)


def test_query_replaces_underscore_with_hyphen_in_region_codes():
    model = _model()
    model._languages = {'en', 'pt-BR'}
    model.target_lang = 'pt_BR'
    added = []
    model.client = SimpleNamespace(add=lambda req: added.append(req))

    model.query(None, SimpleNamespace(source='hello'))

    assert len(added) == 1
    assert 'target=pt-BR' in added[0].url


def test_query_does_nothing_for_an_unsupported_language_pair():
    model = _model()
    model._languages = {'fr', 'de'}
    model.client = SimpleNamespace(
        add=lambda req: (_ for _ in ()).throw(
            AssertionError('should not query an unsupported pair')
        )
    )

    model.query(None, SimpleNamespace(source='hello'))  # must not raise


def test_query_emits_a_cached_match():
    model = _model()
    model.cache = {'hello': [{'target': 'Hallo'}]}
    model.client = SimpleNamespace(
        add=lambda req: (_ for _ in ()).throw(AssertionError('should use the cache'))
    )
    emitted = []
    model.connect('match-found', lambda m, q, r: emitted.append((q, r)))

    model.query(None, SimpleNamespace(source='hello'))

    assert emitted == [('hello', [{'target': 'Hallo'}])]


def test_query_sends_a_translate_request_for_an_uncached_pair():
    added = []
    model = _model()
    model.client = SimpleNamespace(add=lambda req: added.append(req))

    model.query(None, SimpleNamespace(source='hello'))

    assert len(added) == 1
    assert 'key=test-key' in added[0].url
    assert 'source=en' in added[0].url
    assert 'target=af' in added[0].url


# A query made before the language list arrives waits for it (#4677).


def _model_fetching_languages(monkeypatch):
    monkeypatch.setattr(google_translate, 'HTTPClient', FakeHTTPClient)
    monkeypatch.setattr(
        TMModel, 'load_config', lambda self: setattr(self, 'config', {'api_key': 'test-key'})
    )
    return TMModel('google_translate', fake_controller())


def _languages_reply(*codes):
    return json.dumps({'data': {'languages': [{'language': c} for c in codes]}})


def test_query_before_the_languages_arrive_runs_once_they_do(monkeypatch):
    model = _model_fetching_languages(monkeypatch)
    langreq = model.client.added[0]

    model.query(None, SimpleNamespace(source='hello'))
    assert model.client.added == [langreq]

    langreq.emit('http-success', _languages_reply('en', 'af'))

    assert len(model.client.added) == 2
    assert 'q=hello' in model.client.added[1].url


def test_a_failed_languages_request_stops_holding_queries(monkeypatch):
    model = _model_fetching_languages(monkeypatch)

    model.query(None, SimpleNamespace(source='hello'))
    model.client.added[0].emit('http-client-error', 403)

    assert model.languages_known
    assert len(model.client.added) == 1


def test_a_malformed_languages_reply_stops_holding_queries(monkeypatch):
    model = _model_fetching_languages(monkeypatch)

    model.query(None, SimpleNamespace(source='hello'))
    model.client.added[0].emit(
        'http-success', json.dumps({'data': {'languages': [{'name': 'English'}]}})
    )

    assert model.languages_known
    assert model._held_query is None
    assert len(model.client.added) == 1


def test_disable_all_without_an_api_key_leaves_nothing_held(monkeypatch):
    monkeypatch.setattr(
        TMModel, 'load_config', lambda self: setattr(self, 'config', {'api_key': ''})
    )

    model = TMModel('google_translate', fake_controller())
    model.query(None, SimpleNamespace(source='hello'))

    assert getattr(model, '_held_query', None) is None


# got_translation()


def test_got_translation_emits_a_match_on_success():
    model = _model()
    emitted = []
    model.connect('match-found', lambda m, q, r: emitted.append((q, r)))
    response = json.dumps({'data': {'translations': [{'translatedText': 'Hallo'}]}})

    model.got_translation(response, 'hello')

    assert model.cache['hello'] == [{'source': 'hello', 'target': 'Hallo', 'tmsource': 'Google'}]
    assert emitted == [('hello', model.cache['hello'])]


def test_got_translation_unescapes_html_entities():
    model = _model()
    response = json.dumps({'data': {'translations': [{'translatedText': 'Tom &amp; Jerry'}]}})

    model.got_translation(response, 'Tom & Jerry')

    assert model.cache['Tom & Jerry'][0]['target'] == 'Tom & Jerry'


def test_got_translation_disables_all_queries_on_a_malformed_response():
    model = _model()

    model.got_translation('not json at all', 'hello')

    assert model._languages == set()
    assert model.cache == {}


def test_got_translation_disables_all_queries_on_an_unexpected_shape():
    model = _model()

    model.got_translation(json.dumps({'unexpected': 'shape'}), 'hello')

    assert model._languages == set()


# got_languages()


def test_got_languages_populates_the_language_set():
    model = _model()
    model._languages = set()
    response = json.dumps({'data': {'languages': [{'language': 'en'}, {'language': 'af'}]}})

    model.got_languages(response)

    assert model._languages == {'en', 'af'}


def test_got_languages_disables_all_on_a_malformed_response():
    model = _model()

    model.got_languages('not json at all')

    assert model._languages == set()


# got_error()


def test_got_error_disables_all_queries_for_a_refused_key():
    model = _model()

    model.got_error(403, 'hello')

    assert model._languages == set()


def test_got_error_leaves_the_service_on_for_one_refused_string():
    # #4896: a 413 or a 429 turned Google off until a restart.
    for status in (413, 429, 500, 503):
        model = _model()

        model.got_error(status, 'hello')

        assert model._languages == {'en', 'af'}


# Setting the API key from Configure… (#1519).


def _model_with_key(monkeypatch, tmp_path, key):
    monkeypatch.setattr(google_translate, 'HTTPClient', FakeHTTPClient)
    monkeypatch.setattr('virtaal.common.pan_app.get_config_dir', lambda: str(tmp_path))
    if key:
        (tmp_path / 'tm.ini').write_text('[google_translate]\napi_key = %s\n' % key)
    return TMModel('google_translate', fake_controller())


def test_the_api_key_can_be_configured(monkeypatch, tmp_path):
    model = _model_with_key(monkeypatch, tmp_path, '')

    assert model.configure_func == model.configure
    assert [field.key for field in model.settings] == ['api_key']


def test_a_key_set_from_the_dialog_turns_the_service_on(monkeypatch, tmp_path):
    model = _model_with_key(monkeypatch, tmp_path, '')

    model.update_settings({'api_key': 'new-key'})

    assert 'api_key = new-key' in (tmp_path / 'tm.ini').read_text()
    assert not model.languages_known
    assert [r.url for r in model.client.added] == [model.languages_url % {'key': 'new-key'}]
    model.client.added[0].emit('http-success', _languages_reply('en', 'af'))
    model.query(None, SimpleNamespace(source='hello'))
    assert 'key=new-key' in model.client.added[1].url


def test_clearing_the_key_turns_the_service_off(monkeypatch, tmp_path):
    model = _model_with_key(monkeypatch, tmp_path, 'old-key')
    model.client.added[0].emit('http-success', _languages_reply('en', 'af'))
    sent = len(model.client.added)

    model.update_settings({'api_key': ''})
    model.query(None, SimpleNamespace(source='hello'))

    assert model.languages_known
    assert len(model.client.added) == sent
    assert 'api_key = \n' in (tmp_path / 'tm.ini').read_text()


def test_a_new_key_forgets_the_old_keys_answers(monkeypatch, tmp_path):
    model = _model_with_key(monkeypatch, tmp_path, 'old-key')
    old_langreq = model.client.added[0]
    model.cache = {'hello': [{'target': 'Hallo'}]}

    model.update_settings({'api_key': 'new-key'})
    old_langreq.emit('http-client-error', 400)
    model.client.added[1].emit('http-success', _languages_reply('en', 'af'))

    assert model.cache == {}
    assert model._languages == {'en', 'af'}


def test_the_same_key_again_sends_nothing(monkeypatch, tmp_path):
    model = _model_with_key(monkeypatch, tmp_path, 'old-key')

    model.update_settings({'api_key': 'old-key'})

    assert len(model.client.added) == 1


def test_the_key_is_not_logged(monkeypatch, tmp_path, caplog):
    caplog.set_level('DEBUG')
    model = _model_with_key(monkeypatch, tmp_path, '')

    model.update_settings({'api_key': 'secret-key'})
    model.client.added[0].emit('http-client-error', 403)

    assert 'secret-key' not in caplog.text


# The text goes as HTML, its placeables in translate="no" spans (#1423).


def test_query_sends_the_text_as_html_with_its_placeables_left_untranslated():
    from urllib.parse import parse_qs, urlsplit

    added = []
    model = _model()
    model.client = SimpleNamespace(add=lambda req: added.append(req))

    model.query(None, SimpleNamespace(source='Delete %(count)s files < folders & more'))

    (q,) = parse_qs(urlsplit(added[0].url).query)['q']
    assert q == 'Delete <span translate="no">%(count)s</span> files &lt; folders &amp; more'


def test_got_translation_restores_the_units_placeables():
    model = _model()
    emitted = []
    model.connect('match-found', lambda m, q, r: emitted.append(r))
    # As Google returns HTML: the spans kept, an apostrophe as an entity.
    text = 'Verwyder <span translate="no">%(count)s</span> l&#39;êers'
    response = json.dumps({'data': {'translations': [{'translatedText': text}]}})

    model.got_translation(response, 'Delete %(count)s files')

    (match,) = emitted[0]
    assert match['target'] == "Verwyder %(count)s l'êers"
    assert 'tm_target' not in match


def test_got_translation_adds_a_lost_placeable_and_marks_the_suggestion():
    model = _model()
    text = '<span translate="no">%2</span> na'
    response = json.dumps({'data': {'translations': [{'translatedText': text}]}})

    model.got_translation(response, 'Copy %1 to %2')

    (match,) = model.cache['Copy %1 to %2']
    assert match['target'] == '%2 na %1'
    assert match['tm_target'] == '%2 na'


# A file's suggestions (#1679)


def _bulk_model():
    model = _model()
    model.client = FakeHTTPClient()
    model._disable_all = lambda reason: model._languages.clear()
    return model


def test_a_file_fetch_posts_many_q_in_one_request():
    model = _bulk_model()

    assert model.bulk_ready() and model.billed
    request = model.bulk_send(['Open', 'Close'])
    reply = {'data': {'translations': [{'translatedText': 'Maak oop'}, {'translatedText': ''}]}}
    found = model.bulk_parse(['Open', 'Close'], json.dumps(reply).encode('utf-8'))

    assert model.client.added == [request]
    assert request.url == model.batch_url % {'key': 'test-key'}
    assert json.loads(request.data) == {
        'q': ['Open', 'Close'],
        'source': 'en',
        'target': 'af',
        'format': 'html',
    }
    assert found['Open'][0]['target'] == 'Maak oop' and found['Close'] == []


def test_a_file_fetch_keeps_to_googles_limits(monkeypatch):
    monkeypatch.setattr(TMModel, 'BULK_CHARS', 300)
    model = _bulk_model()
    sources = ['x'] * 130 + ['y' * 200] * 2

    batches = model.bulk_batches(sources)

    assert [len(b) for b in batches] == [128, 3, 1]


def test_a_file_fetch_needs_a_key_and_the_languages():
    model = _bulk_model()
    model.config = {'api_key': ''}
    assert not model.bulk_ready()
    model = _bulk_model()
    model._languages = {'en'}
    assert not model.bulk_ready()


def test_a_file_fetch_stops_for_a_refused_key():
    model = _bulk_model()
    request = model.bulk_send(['Open'])

    assert model.bulk_wait(request, 403) is None
    assert not model.bulk_ready()


# A reply asked for before a language change (#4878)


def test_a_reply_for_the_previous_target_language_is_dropped():
    added = []
    model = _model()
    model.client = SimpleNamespace(add=added.append)
    emitted = []
    model.connect('match-found', lambda m, q, r: emitted.append(q))
    model.query(None, SimpleNamespace(source='hello'))

    model._set_target_lang(None, 'de')
    reply = {'data': {'translations': [{'translatedText': 'Hallo'}]}}
    added[0].emit('http-success', json.dumps(reply))

    assert emitted == []
    assert model.cache == {}
