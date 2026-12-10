"""Encounter state files keep their exact text when written through the C JSON encoder."""
import io
import json

from sandbox.experiments.linked.continuation import EncounterContinuation


def test_continuation_file_text_equals_json_dump(tmp_path):
    path = tmp_path / 'continuation.json'
    journal = EncounterContinuation(path, {'run': 'fixture'})
    request = {'action': 'ask', 'question': 'Fictional question, 胸痛, ü'}
    journal.invoke('role', request, lambda: {'reply': 'Fictional reply', 'values': [1, 2.5, None, True, {}]})
    journal.save()
    expected = io.StringIO()
    json.dump(journal.data, expected, ensure_ascii=False, allow_nan=False)
    assert path.read_text(encoding='utf-8') == expected.getvalue()
    resumed = EncounterContinuation(path, {'run': 'fixture'})
    assert resumed.data['entries'] == journal.data['entries']
