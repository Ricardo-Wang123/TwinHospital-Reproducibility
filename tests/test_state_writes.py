"""State files rewritten after every event or operation go through the C JSON encoder and keep their content."""

import io
import json

from twinhospital.linked.native_his import NativeOpenHISPort, write_private
from twinhospital.linked.protocol_his import PaperProtocolPort


def test_hospital_state_files_are_one_line_with_the_same_content(tmp_path):
    native = NativeOpenHISPort(tmp_path / "native", diagnosis_mapping={})
    native.state["bindings"]["run-1:case-1"] = {
        "patient_id": "fictional-1",
        "note": "胸痛, ü",
        "values": [1, 2.5, None, True],
    }
    native._save()
    protocol = PaperProtocolPort(native)
    protocol.state["queues"]["fictional-queue"] = {"items": ["a", "ü"]}
    protocol._save()
    for port, name in ((native, "native_state.json"), (protocol, "protocol_state.json")):
        text = (tmp_path / "native" / name).read_text(encoding="utf-8")
        assert text == json.dumps(port.state, ensure_ascii=False)
    assert NativeOpenHISPort(tmp_path / "native", diagnosis_mapping={}).state == native.state
    assert PaperProtocolPort(NativeOpenHISPort(tmp_path / "native", diagnosis_mapping={})).state == protocol.state


def test_other_private_files_keep_their_indented_text(tmp_path):
    value = {"session_id": "fictional", "rows": [{"id": 1, "name": "ü"}], "empty": {}}
    write_private(tmp_path / "meta.json", value)
    expected = io.StringIO()
    json.dump(value, expected, ensure_ascii=False, indent=2)
    assert (tmp_path / "meta.json").read_text(encoding="utf-8") == expected.getvalue()
    assert (tmp_path / "meta.json").stat().st_mode & 0o777 == 0o600
