"""Triage prompt rendering tests."""

from ymir.agents.triage.agent import PROMPTS_DIR
from ymir.agents.utils import render_template
from ymir.common.models import TriageInputSchema


class TestTriageTemplate:
    def test_renders_basic(self):
        result = render_template(
            "prompt.j2",
            TriageInputSchema(issue="RHEL-12345", is_older_zstream=False),
            template_dir=PROMPTS_DIR,
        )
        assert "RHEL-12345" in result
        assert "Fedora" in result
        assert "zstream_search" not in result
        assert "centos-stream" in result
        assert "redhat/rhel/rpms" not in result

    def test_renders_older_zstream(self):
        result = render_template(
            "prompt.j2",
            TriageInputSchema(issue="RHEL-12345", is_older_zstream=True),
            template_dir=PROMPTS_DIR,
        )
        assert "RHEL-12345" in result
        assert "zstream_search" in result
        assert "Do not use upstream patches for older z-streams" in result

    def test_renders_needs_internal_fix(self):
        result = render_template(
            "prompt.j2",
            TriageInputSchema(
                issue="RHEL-189361",
                needs_internal_fix=True,
                internal_target_branch="rhel-10.2",
            ),
            template_dir=PROMPTS_DIR,
        )
        assert "RHEL-189361" in result
        assert "clone_repository" in result
        assert "redhat/rhel/rpms" in result
        assert "rhel-10.2" in result
        assert "centos-stream" in result
        assert "clone_path" in result
        assert "/git-repos/RHEL-189361/" in result

    def test_renders_needs_internal_fix_modular_stream_branch(self):
        result = render_template(
            "prompt.j2",
            TriageInputSchema(
                issue="RHEL-160675",
                needs_internal_fix=True,
                internal_target_branch="stream-squid-4-rhel-8.10.0",
            ),
            template_dir=PROMPTS_DIR,
        )
        assert "clone_repository" in result
        assert "redhat/rhel/rpms" in result
        assert "stream-squid-4-rhel-8.10.0" in result
        assert "/git-repos/RHEL-160675/" in result

    def test_renders_needs_internal_fix_without_branch_falls_back(self):
        result = render_template(
            "prompt.j2",
            TriageInputSchema(
                issue="RHEL-12345",
                needs_internal_fix=True,
                internal_target_branch=None,
            ),
            template_dir=PROMPTS_DIR,
        )
        assert "centos-stream" in result
        assert "redhat/rhel/rpms" not in result
