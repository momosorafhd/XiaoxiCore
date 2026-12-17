"""Fingerprints of public-v1, public-v2 and public-v2.1 factory templates, excluding private settings."""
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
        "99c66faaacc44c3fb743e9c462ce802202affcf248bb9106861e1fdb8a6d0bf2",
        "ef6fb2e79c4ead194c6fb965baff5896bedc8c91d25703342a3e7a1fe1d09f55"
    ],
    "initial.intro": [
        "43658ed729e1114c8ad465ed62c1dc7df5c9dec5cefde16685a555f823ca16c2",
        "f6341e0af81c4f54205967609c6c6b5902b07982d4cf8df273c35f30cdd5ed7d"
    ],
    "initial.environment": [
        "2a0fa54c10fee5b7ffe1f2b09be8ad02d51c529c0e738831cf7de4df73af259a"
    ],
    "stage.summaries": [
        "72f047a3bcddd3c6d4ce9d51622588793fad8969b607fc46c0f229331ec83bcf",
        "a13f6c6f0e9d8c377ed34ff7b85a058e381cd0843e90192b1dfc7b2d6060989e"
    ],
    "message.owner": [
        "4aec5128cdaccfe03eaea903f43d6ef81d52b5314c8d39b7359365a9ca03fa9a",
        "6e9d0028ec545b9e72b2451fec4396dd72ed0893ce105c3922010cf3a995f9b8"
    ],
    "message.provenance": [
        "2462dc845e2f2dcbce6326f686950805058d00cc866cd23a606ffa37372951e2"
    ],
    "dream.instructions": [
        "f4f5d9c36a464f94cf5fe0fddf58d036b0e4433ba075438778ac18c7b4185a09",
        "a869bdb842d0dc1bf44ef846232132a7ea689d2b58962e7befaf3c3ac9314f21"
    ],
    "dream.recording_contract": [
        "88fee32074c36da3e528b91641adbbb0beb8eb363924fc7da2eab0a806f14fed",
        "9fdf64695165d6d78fdc809de6030d0732ebbe5184ada514bb28a5db2c7d1738"
    ],
    "work.instructions": [
        "6c8aab59d82be4012eec20e65b8ad50b2e6ede5c71224b379b0fd0a5de98ba12",
        "f91d9d7972f00d91a335cbafe4564befeb48c68b435ca31bfb5d982e053002df"
    ],
    "event.task_result": [
        "2f76bbf097a319f823e6db105674f7a6c04fa56b911adc3038725a24df95cc05"
    ],
    "event.notice": [
        "d98eb1a03fceb371f9b9af1be961be6031304908ca95038cdc152fba8946cc76",
        "999b8e06bcdcc259b4e7a40a3b908c333c54148ef69b2e2d5aa2af0db6489d09"
    ],
    "event.truncation": [
        "a35d30916c054dd4174b59593ba3ca965b342730e21488dcf8c898cdb2b84f64"
    ],
    "native.compaction.instructions": [
        "7dc06ae78e2dc9a323e71ad2b441df941098533ed3b9377d68301d8dac17b46d"
    ],
    "native.compaction.checkpoint": [
        "2ec1e353f6539d69b461f9242a9f2fd08b0ebd711d72af30660c4e6a7d2a48aa"
    ],
    "initial.library_deferred": [
        "74113f9d1beca6bce7400a36a3e8e5fe17226d0bb38316128e6d0879a179a687"
    ],
    "think.instructions": [
        "080dc7b70928ac39efa186c3450d9da9861350096ecff9522fb8c7dae12bfcc1"
    ],
    "daily.dispatch": [
        "58311ca7ca221445deaa1e5293b58a82811815de98e688fad722d218990e1b2d"
    ],
    "handoff.summary": [
        "4851723953df20a64af3cf0800a55891ae3ef7f75cd03e6e12a0d347c2b64c1a"
    ],
    "handoff.originals": [
        "e7c564313dc655af0de3ad465a2ef2bd9654aea1efb688ed34bbee69de0ddc44"
    ],
    "maintenance.output": [
        "daaeedd84729647a0dc38cb4702eaf191cb5479aa003c1fe732a86f896e4f182"
    ],
    "maintenance.instructions": [
        "cbc1ef80a3cca4b833df44e4944d167e3c3ae1f6a5fed6192d8aff8355df02b4"
    ],
    "dream.stage_summaries": [
        "6b9a18f65d67303269001cb2ce9f51890b5c984b56343901e7b6de9beadcd16f"
    ],
    "maintenance.materials": [
        "1fe4ba0e9b487ca61cf294ea0d8a2cb40b1c87bec62edde4aa6239c1ea5a1f02"
    ],
    "event.idle_tick": [
        "6319c9d7b9569ae0bbecead41551a2f9e97ccb3f152c87fd01955464f5b254c1"
    ],
    "event.recovery": [
        "591132fe4bd3588d706aac393a4e31d3b5dcfdd629591290066e5942010d44f8"
    ]
}
