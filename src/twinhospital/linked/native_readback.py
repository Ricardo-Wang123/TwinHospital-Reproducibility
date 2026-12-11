"""Read the stored OpenHIS document and medication signature state."""

import json


VALID_SIGNED_REQUEST_STATES = frozenset({"ACTIVE", "VERIFIED", "COMPLETED"})


def document_body(doc):
    content = doc["content"]
    if isinstance(content, str):
        content = json.loads(content)
    return json.loads(content["content"][0]["content"][0]["text"])
