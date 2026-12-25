# Copyright SUSE LLC
# SPDX-License-Identifier: MIT
"""Sync Gitea pull requests to dashboard."""

from logging import getLogger
from pprint import pformat
from types import SimpleNamespace
from typing import Any

from openqabot.types.pullrequest import PullRequest

from .loader.amqp_listener import AMQPListener
from .loader.gitea import (
    get_open_prs,
    get_submissions_from_open_prs,
    make_submission_from_gitea_pr,
    make_token_header,
)
from .loader.gitea_feedback import update_skipped_warnings
from .loader.qem import update_submission, update_submissions

log = getLogger("bot.giteasync")


class GiteaSync:
    """Synchronization of Gitea PRs to dashboard."""

    def __init__(self, args: SimpleNamespace) -> None:
        """Initialize the GiteaSync class."""
        self.dry: bool = args.dry
        self.fake_data: bool = args.fake_data
        self.gitea_token: dict[str, str] = make_token_header(args.gitea_token)
        self.pr_number: int | None = args.pr_number
        self.gitea_projects: list[str] = list(args.gitea_project)
        self.allow_build_failures: bool = args.allow_build_failures
        self.consider_unrequested_prs: bool = args.consider_unrequested_prs
        self.retry = args.retry
        self.amqp = args.amqp
        self.amqp_url = args.amqp_url
        self.amqp_listener = AMQPListener(
            url=args.amqp_url,
            routing_keys=[
                "suse.src.*.pull_request.opened",
                "suse.src.*.pull_request_review_request.review_requested",
            ],
            handler=self._on_amqp_message,
        )
        self.skip_initial_sync = args.skip_initial_sync

    def __call__(self) -> int:
        """Run the synchronization process from Gitea to dashboard."""
        ret = 0
        if not self.skip_initial_sync:
            ret = self._initial_sync()
        if not self.amqp:
            return ret
        self.amqp_listener.listen()
        return 0

    def _initial_sync(self) -> int:
        open_prs: list[Any] = []
        for project in self.gitea_projects:
            prs = get_open_prs(
                self.gitea_token,
                project,
                number=self.pr_number,
            )
            log.info(
                "Loaded %d active PRs from %s",
                len(prs),
                project,
            )
            open_prs.extend(prs)
        results = get_submissions_from_open_prs(
            open_prs,
            self.gitea_token,
            only_successful_builds=not self.allow_build_failures,
            only_requested_prs=not self.consider_unrequested_prs,
            fake_data=self.fake_data,
        )
        update_skipped_warnings(results, self.gitea_token, dry=self.dry)
        submissions = [res.submission for res in results if res.submission]

        log.debug("Data for %d submissions: %s", len(submissions), pformat(submissions))
        if self.dry:
            log.info("Dry run: Would update QEM Dashboard data for %d submissions", len(submissions))
            return 0
        log.info("Syncing Gitea PRs to QEM Dashboard: Considering %d submissions", len(submissions))
        if self.pr_number is not None:
            # A full sync of just this PR would deactivate all other PRs of its project
            return max((update_submission(s, retry=self.retry) for s in submissions), default=0)
        return update_submissions(submissions, params={"type": "git"}, retry=self.retry)

    def _on_amqp_message(self, message: dict[str, Any], _: str) -> None:
        pr = PullRequest.from_json(message["pull_request"])
        if pr and pr.project in self.gitea_projects:
            log.info("PR #%s on %s %s", pr.number, pr.project, message["action"])
            res = make_submission_from_gitea_pr(
                pr,
                self.gitea_token,
                only_successful_builds=not self.allow_build_failures,
                only_requested_prs=not self.consider_unrequested_prs,
                fake_data=self.fake_data,
            )
            update_skipped_warnings([res], self.gitea_token, dry=self.dry)
            submission = res.submission
            log.debug("Submission: %s", submission)
            if submission and not self.dry:
                log.info("Updating PR %s on QEM Dashboard", pr.key)
                ret = update_submission(submission, retry=self.retry)
                log.debug("update_submission returned %d", ret)
