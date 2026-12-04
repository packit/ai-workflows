from ymir.common.constants import RedisQueues, is_sustaining_deployment, is_sustaining_issue


def test_sustaining_queue_selection(monkeypatch):
    monkeypatch.setenv("SUSTAINING", "TRUE")
    assert is_sustaining_deployment()
    assert is_sustaining_issue(["sustaining"])
    assert not is_sustaining_issue([])
    assert (
        RedisQueues.get_backport_queue_for_branch("rhel-9.8.0", True) == "backport_queue_c9s_sustaining_todo"
    )
    assert RedisQueues.get_rebase_queue_for_container("c10s") == "rebase_queue_c10s_sustaining"
    assert RedisQueues.get_rebuild_queue_for_branch("rhel-10.2.0", sustaining=False) == "rebuild_queue_c10s"
    assert "merge_consolidation_queue_sustaining" not in RedisQueues.all_queues()
    assert "rebuild_queue_c9s_sustaining_todo" in RedisQueues.input_queues()


def test_consolidation_hash_follows_deployment(monkeypatch):
    from ymir.common.merge_queue import _consolidation_hash_key

    monkeypatch.setenv("SUSTAINING", "true")
    assert _consolidation_hash_key() == "merge_consolidation_queue_sustaining"
    monkeypatch.delenv("SUSTAINING")
    assert _consolidation_hash_key() == "merge_consolidation_queue"
