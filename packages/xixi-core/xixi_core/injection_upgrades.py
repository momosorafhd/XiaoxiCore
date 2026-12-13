"""Fingerprints of public-v1 and public-v2 factory templates, excluding private settings."""
import hashlib
import json

FIELDS = ("id", "name", "body", "enabled", "order", "sessionKinds", "placement")


def signature(item):
    values = [item[key] for key in FIELDS]
    return hashlib.sha256(json.dumps(values, ensure_ascii=False).encode("utf-8")).hexdigest()


# Only entries with a changed default are eligible. Recompute with signature()
# on the old release's BY_ID entries, never from a live persona database.
OLD_DEFAULTS = {
    "dsh.system": [
        "99c66faaacc44c3fb743e9c462ce802202affcf248bb9106861e1fdb8a6d0bf2"
    ],
    "initial.intro": [
        "43658ed729e1114c8ad465ed62c1dc7df5c9dec5cefde16685a555f823ca16c2"
    ],
    "initial.environment": [
        "2a0fa54c10fee5b7ffe1f2b09be8ad02d51c529c0e738831cf7de4df73af259a"
    ],
    "stage.summaries": [
        "72f047a3bcddd3c6d4ce9d51622588793fad8969b607fc46c0f229331ec83bcf"
    ],
    "message.owner": [
        "4aec5128cdaccfe03eaea903f43d6ef81d52b5314c8d39b7359365a9ca03fa9a",
        "6e9d0028ec545b9e72b2451fec4396dd72ed0893ce105c3922010cf3a995f9b8"
    ],
    "message.provenance": [
        "2462dc845e2f2dcbce6326f686950805058d00cc866cd23a606ffa37372951e2"
    ],
    "dream.instructions": [
        "f4f5d9c36a464f94cf5fe0fddf58d036b0e4433ba075438778ac18c7b4185a09"
    ],
    "dream.recording_contract": [
        "88fee32074c36da3e528b91641adbbb0beb8eb363924fc7da2eab0a806f14fed"
    ],
    "work.instructions": [
        "6c8aab59d82be4012eec20e65b8ad50b2e6ede5c71224b379b0fd0a5de98ba12"
    ],
    "event.task_result": [
        "2f76bbf097a319f823e6db105674f7a6c04fa56b911adc3038725a24df95cc05"
    ],
    "event.notice": [
        "d98eb1a03fceb371f9b9af1be961be6031304908ca95038cdc152fba8946cc76"
    ],
    "event.truncation": [
        "a35d30916c054dd4174b59593ba3ca965b342730e21488dcf8c898cdb2b84f64"
    ]
}
