"""Hard-exit this fixture child after refresh COMPLETE or durable preparation."""

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

# Reuse the suite's isolated HOME, native thread limits and offline embedding.
import conftest

from mempalace import embedding as embedding_mod, mine_refresh, miner
from mempalace.backends import embedding_wrapper
from mempalace.backends.chroma import ChromaBackend


def hard_exit(*_args):
    os._exit(29)


def prepare_then_exit(path, payload, **kwargs):
    result = original_publish(path, payload, **kwargs)
    if payload["event"] == "prepared":
        os._exit(31)
    return result


if __name__ == "__main__":
    project, palace, plan, progress = sys.argv[1:5]
    ef = conftest._TEST_EMBEDDING_FUNCTION
    ChromaBackend._resolve_embedding_function = staticmethod(lambda **_: ef)
    # Writes embed through the wrapper, which resolves the configured model
    # itself; keep the child offline the same way the suite's conftest does.
    embedding_wrapper._embed_texts = lambda texts, **_: ef(input=list(texts))
    embedding_mod.get_embedding_function = lambda *_, **__: ef
    miner._compute_topic_tunnels_for_wing = lambda _wing: 0
    if sys.argv[5:] == ["--after-prepared"]:
        original_publish = mine_refresh._atomic_write_json
        mine_refresh._atomic_write_json = prepare_then_exit
    else:
        assert not sys.argv[5:], "unknown fixture crash point"
        mine_refresh._complete_refresh = hard_exit
    miner.mine(project, palace, manifest_path=plan, progress_jsonl=progress)
    raise AssertionError("fixture did not reach the refresh crash window")
