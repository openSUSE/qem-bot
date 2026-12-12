# Copyright SUSE LLC
# SPDX-License-Identifier: MIT
"""Test Gitea sync."""

from __future__ import annotations

import logging
import re
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast
from urllib.error import HTTPError
from urllib.parse import urljoin, urlparse

import pytest
import requests
import responses
from lxml import etree  # ruff: ignore[typing-only-third-party-import]  # ty: ignore[unresolved-import]
from responses import GET, matchers

from openqabot.config import settings
from openqabot.errors import FetchPullRequestsError
from openqabot.giteasync import GiteaSync
from openqabot.loader.fixtures import read_utf8, read_xml
from openqabot.loader.gitea import (
    EvaluatedPR,
    SkipReason,
    add_packages_from_files,
    read_json_file,
    review_pr,
)
from openqabot.loader.obs import add_build_results
from openqabot.loader.repourl import compute_repo_url_for_job_setting
from openqabot.types.channels import Repos
from openqabot.types.channels.slfo import get_product_name, get_product_name_and_version_from_scmsync
from openqabot.types.pullrequest import PullRequest

if TYPE_CHECKING:
    from pytest_mock import MockerFixture


@pytest.fixture
def fake_gitea_api() -> None:
    host = "https://src.suse.de"
    pulls_url = urljoin(host, "api/v1/repos/products/SLFO/pulls")
    issues_url = urljoin(host, "api/v1/repos/products/SLFO/issues")

    patchinfo_path = "products/SLFO/raw/commit/2cf58b3a9c32d139470a5f32d5aa64efbd0fa90dda0144b09421709252fcb0ea/patchinfo.23193048203482931/_patchinfo"  # ruff: ignore[line-too-long]
    patchinfo_data = Path("tests/fixtures/responses/patch-info.xml").read_bytes()
    responses.add(GET, pulls_url + "?state=open", json=read_json_file("pulls"))
    responses.add(GET, re.compile(pulls_url + r"\?state=open&page=.*"), json=[])
    responses.add(GET, pulls_url + "/124/reviews", json=read_json_file("reviews-124"))
    responses.add(GET, pulls_url + "/124/files", json=read_json_file("files-124"))
    responses.add(GET, re.compile(pulls_url + r"/.*/reviews"), json=[])
    responses.add(GET, re.compile(pulls_url + r"/.*/files"), json=[])
    responses.add(GET, issues_url + "/124/comments", json=read_json_file("comments-124"))
    responses.add(GET, re.compile(issues_url + r"/.*/comments"), json=[])
    responses.add(GET, urljoin(host, patchinfo_path), body=patchinfo_data)
    responses.add(
        GET,
        re.compile(r"https://smelt\.suse\.de/api/experimental/v2/updates/.*"),
        json={
            "status": "success",
            "data": {
                "id": "src.suse.de:products:SLFO:124",
                "priority": 1325,
                "is_emergency": False,
            },
        },
    )


@pytest.fixture
def fake_gitea_api_post_review_comment() -> None:
    url = "https://src.suse.de/api/v1/repos/orga/repo/issues/42/comments"
    msg = "@qam-openqa-review: approved\naccepted\nTested commit: 12345"
    responses.post(url, match=[matchers.json_params_matcher({"body": msg})])


@pytest.fixture
def fake_dashboard_replyback() -> None:
    def reply_callback(request: Any) -> tuple[int, dict[str, str], Any]:
        return (200, {}, request.body)

    responses.add_callback(
        responses.PATCH,
        re.compile(f"{settings.qem_dashboard_url}api/incidents"),
        callback=reply_callback,
        match=[matchers.query_param_matcher({"type": "git"})],
    )


@pytest.fixture
def fake_repo() -> None:
    url = f"{settings.obs_download_url}/SUSE:/SLFO:/1.1.99:/PullRequest:/124:/SLES/standard/repo/"
    listing = Path("tests/fixtures/responses/test-product-repo.json").read_bytes()
    responses.add(GET, url, body=listing, match=[matchers.query_param_matcher({"jsontable": "1"})])


def fake_osc_http_get(url: str) -> etree.ElementTree:
    if url == f"{settings.obs_url}/build/SUSE:SLFO:1.1.99:PullRequest:124/_result":
        return read_xml("build-results-124-SUSE:SLFO:1.1.99:PullRequest:124")
    if url == f"{settings.obs_url}/build/SUSE:SLFO:1.1.99:PullRequest:124:SLES/_result":
        return read_xml("build-results-124-SUSE:SLFO:1.1.99:PullRequest:124:SLES")
    raise AssertionError("Code tried to query unexpected OSC URL: " + url)  # pragma: no cover


def noop_osc_http_get(_url: str) -> etree.ElementTree:
    return read_xml("empty-build-results")


def fake_osc_xml_parse(data: Any) -> Any:
    return data  # fake_osc_http_get already returns parsed XML so just return that


def fake_urllib_http_error(data: Any) -> Any:
    with Path("tests/fixtures/responses/empty-build-results.xml").open("rb") as fp:
        raise HTTPError(data, 404, "Not found", cast("Any", {}), fp)


def fake_osc_get_config(override_apiurl: str) -> None:
    assert override_apiurl == settings.obs_url


def fake_get_multibuild_data(obs_project: str) -> str:
    if obs_project == "SUSE:SLFO:1.1.99:PullRequest:124":
        url = f"http://obs/build/{obs_project}/000productcompose/_multibuild"
        raise HTTPError(url, 404, "Not found", cast("Any", {}), None)
    assert obs_project == "SUSE:SLFO:1.1.99:PullRequest:124:SLES"
    return read_utf8("_multibuild-124-" + obs_project + ".xml")


def fake_get_productcompose_contents(obs_project: str) -> list[str]:
    assert obs_project == "SUSE:SLFO:1.1.99:PullRequest:124:SLES"
    return [read_utf8("productcompose-124-" + obs_project + ".yaml")]


@pytest.fixture
def args() -> SimpleNamespace:
    return SimpleNamespace(
        dry=False,
        fake_data=False,
        token="123",
        gitea_token="456",
        retry=False,
        gitea_project=["products/SLFO"],
        allow_build_failures=True,
        consider_unrequested_prs=False,
        pr_number=None,
        openqa_instance=urlparse("https://openqa.suse.de"),
        amqp=False,
        amqp_url="",
        skip_initial_sync=False,
    )


def patch_http_get(mocker: MockerFixture, side_effect: Any) -> None:
    """Patch every loader module that reads OBS results."""
    for module in ("obs", "parentbuild"):
        mocker.patch(f"openqabot.loader.{module}.http_GET", side_effect=side_effect)


@pytest.fixture
def gitea_sync_mocks(mocker: MockerFixture) -> None:
    patch_http_get(mocker, fake_osc_http_get)
    mocker.patch("osc.util.xml.xml_parse", side_effect=fake_osc_xml_parse)
    mocker.patch("osc.conf.get_config", side_effect=fake_osc_get_config)
    mocker.patch("openqabot.loader.obs.get_multibuild_data", side_effect=fake_get_multibuild_data)
    mocker.patch(
        "openqabot.loader.productcompose.get_productcompose_contents", side_effect=fake_get_productcompose_contents
    )


def run_gitea_sync(
    mocker: MockerFixture,
    caplog: pytest.LogCaptureFixture,
    args: SimpleNamespace,
    *,
    no_build_results: bool = False,
) -> None:
    caplog.set_level(logging.DEBUG, logger="bot.giteasync")
    caplog.set_level(logging.DEBUG, logger="bot.loader.gitea")
    caplog.set_level(logging.DEBUG, logger="bot.loader.obs")

    if no_build_results:
        patch_http_get(mocker, noop_osc_http_get)

    assert GiteaSync(args)() == 0


@responses.activate
@pytest.mark.usefixtures("fake_gitea_api", "fake_dashboard_replyback", "gitea_sync_mocks")
def test_gitea_sync_on_dry_run_does_not_sync(args: SimpleNamespace, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG, logger="bot.giteasync")
    args.dry = True
    assert GiteaSync(args)() == 0
    assert "Dry run: Would update QEM Dashboard data for 1 submissions" in caplog.text


@responses.activate
@pytest.mark.usefixtures("fake_gitea_api", "fake_dashboard_replyback", "gitea_sync_mocks")
def test_sync_with_product_repo(mocker: MockerFixture, caplog: pytest.LogCaptureFixture, args: SimpleNamespace) -> None:
    mocker.patch("openqabot.config.settings.obs_products", "SLES")
    run_gitea_sync(mocker, caplog, args)
    expected_repo = "SUSE:SLFO:1.1.99:PullRequest:124:SLES"
    assert "Relevant archs for " + expected_repo + ": ['aarch64', 'x86_64']" in caplog.messages
    assert "Loaded 7 active PRs from products/SLFO" in caplog.messages
    assert "Fetching info for PR git:products/SLFO:131 from Gitea" in caplog.messages
    assert "Syncing Gitea PRs to QEM Dashboard: Considering 1 submissions" in caplog.messages
    assert any("/api/experimental/v2/updates/" in cast("Any", call.request).url for call in responses.calls)
    assert len(cast("Any", responses.calls[-1].response).json()) == 1
    submission = cast("Any", responses.calls[-1].response).json()[0]
    assert submission["number"] == 124
    assert submission["packages"] == ["tree"]
    channels = submission["channels"]
    failed_or_unpublished = submission["failed_or_unpublished_packages"]
    for arch in ["aarch64", "x86_64"]:  # ppc64le skipped as not present in _multibuild
        channel = "#".join([f"{expected_repo}:{arch}", "15.99"])
        assert channel in channels
        assert channel not in failed_or_unpublished
    assert submission["project"] == "products/SLFO"
    assert submission["url"] == "https://src.suse.de/products/SLFO/pulls/124"
    assert submission["inReview"]
    assert submission["inReviewQAM"]
    assert submission["isActive"]
    assert not submission["approved"]
    assert not submission["embargoed"]
    assert submission["priority"] == 1325

    # expect the scminfo from the product repo of the configured product
    assert "18bfa2a23fb7985d5d0" in submission["scminfo"]
    assert "18bfa2a23fb7985d5d0" in submission["scminfo_SLES"]


@responses.activate
@pytest.mark.usefixtures("fake_gitea_api", "fake_repo", "fake_dashboard_replyback", "gitea_sync_mocks")
def test_sync_with_product_version_from_repo_listing(
    mocker: MockerFixture,
    args: SimpleNamespace,
    caplog: pytest.LogCaptureFixture,
) -> None:
    mocker.patch("openqabot.config.settings.obs_repo_type", "standard")  # has no scmsync so repo listing is used
    run_gitea_sync(mocker, caplog, args)

    expected_repo = "SUSE:SLFO:1.1.99:PullRequest:124:SLES"
    submission = cast("Any", responses.calls[-1].response).json()[0]
    channels = submission["channels"]
    for arch in ["aarch64", "x86_64"]:  # ppc64le skipped as not present in _multibuild
        channel = "#".join([f"{expected_repo}:{arch}", "16.0"])  # the 16.0 comes from repo listing
        assert channel in channels
    requests_to_download_repo = [
        r for r in responses.calls if cast("Any", r.request).url.startswith(settings.obs_download_url)
    ]
    assert len(requests_to_download_repo) == 1


@responses.activate
@pytest.mark.usefixtures("fake_gitea_api", "fake_dashboard_replyback", "gitea_sync_mocks")
def test_sync_with_codestream_repo(
    mocker: MockerFixture, args: SimpleNamespace, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG, logger="bot.giteasync")
    mocker.patch("openqabot.config.settings.obs_repo_type", "standard")
    mocker.patch("openqabot.config.settings.obs_products", "")
    run_gitea_sync(mocker, caplog, args)

    # expect the codestream repo to be used


@responses.activate
@pytest.mark.usefixtures("fake_gitea_api", "fake_dashboard_replyback", "gitea_sync_mocks")
def test_sync_without_results(mocker: MockerFixture, caplog: pytest.LogCaptureFixture, args: SimpleNamespace) -> None:
    args.allow_build_failures = False
    run_gitea_sync(mocker, caplog, args, no_build_results=True)
    m = (
        "Skipping PR git:products/SLFO:124: "
        "No packages have been built/published (there are 0 failed/unpublished packages)"
    )
    assert m in caplog.messages


def test_extracting_product_name_and_version() -> None:
    assert not get_product_name("1.1.99:PullRequest:166")
    assert get_product_name("1.1.99:PullRequest:166:SLES") == "SLES"

    slfo_url = "https://src.suse.de/user1/SLFO.git?onlybuild=tree#f229f"
    prod_ver = get_product_name_and_version_from_scmsync(slfo_url)
    assert prod_ver == ("", "")
    prod_url = "https://src.suse.de/products/SLES#15.99"
    prod_ver = get_product_name_and_version_from_scmsync(prod_url)
    assert prod_ver == ("SLES", "15.99")


def test_handling_unavailable_build_info(mocker: MockerFixture, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger="bot.loader.obs")
    patch_http_get(mocker, fake_urllib_http_error)
    mocker.patch("openqabot.loader.obs.get_multibuild_data", side_effect=fake_urllib_http_error)
    submission = {"packages": []}
    add_build_results(submission, ["https://foo/project/show/bar"], fake_data=False)
    assert submission["successful_packages"] == []
    assert submission["failed_or_unpublished_packages"] == ["bar"]
    assert "Could not determine relevant architectures for bar" in caplog.text
    assert "Build results for project bar unreadable, skipping:" in caplog.text
    assert "Traceback" not in caplog.text


@responses.activate
@pytest.mark.usefixtures("fake_gitea_api_post_review_comment")
def test_reviewing_pr() -> None:
    assert review_pr({"token": "foo"}, "orga/repo", 42, "accepted", "12345", approve=True) is True


def test_computing_repo_url(mocker: MockerFixture) -> None:
    mocker.patch("openqabot.loader.repourl.published_products", return_value=frozenset({"Foo", "Foo-Bar"}))
    repos = Repos("SUSE:SLFO", "1.2", "x86_64")

    url = compute_repo_url_for_job_setting("base", repos, "Foo", "16.0")
    expected_url = "base/SUSE:/SLFO:/1.2/product/repo/Foo-16.0-x86_64/"
    assert url == expected_url

    url = compute_repo_url_for_job_setting("base", repos, ["Foo", "Foo-Bar"], "16.0")
    expected_url += ",base/SUSE:/SLFO:/1.2/product/repo/Foo-Bar-16.0-x86_64/"
    assert url == expected_url

    # Test with empty product_version should now raise ValueError
    repos_no_ver = Repos("SUSE:SLFO", "1.2", "x86_64", "")
    with pytest.raises(ValueError, match="Product version must be provided for Foo"):
        compute_repo_url_for_job_setting("base", repos_no_ver, "Foo", None)


def test_computing_repo_url_of_product_not_in_product_repo(mocker: MockerFixture) -> None:
    mocker.patch("openqabot.loader.repourl.published_products", return_value=frozenset({"SLES-NVIDIA"}))
    repos = Repos("SUSE:SLFO", "1.3:PullRequest:10936:SLES-NVIDIA", "aarch64", "16.1")

    url = compute_repo_url_for_job_setting("base", repos, ["SLES"], "16.1")

    assert url == "base/SUSE:/SLFO:/1.3:/PullRequest:/10936:/SLES-NVIDIA/product/repo/SLES-NVIDIA-16.1-aarch64/"


def test_adding_packages_from_files() -> None:
    submission = {"packages": []}
    files = [
        {"filename": "foo/_patchinfo", "raw_url": "foo"},
        {"filename": "bar/_patchinfo", "raw_url": "bar"},
        {"filename": "baz/_patchinfo", "raw_url": None},
    ]
    add_packages_from_files(submission, {}, files, fake_data=True)
    assert submission["packages"] == ["tree", "tree"], "package added twice (once for each patchinfo with raw_url)"


def test_gitea_sync_skips_initial_on_request(
    args: SimpleNamespace, mocker: MockerFixture, caplog: pytest.LogCaptureFixture
) -> None:
    args.skip_initial_sync = True
    run_gitea_sync(mocker, caplog, args)


@pytest.mark.parametrize(("pr_number", "full_sync"), [(None, True), (124, False)])
def test_gitea_sync_updates_a_single_pr_without_a_full_sync(
    args: SimpleNamespace, mocker: MockerFixture, pr_number: int | None, *, full_sync: bool
) -> None:
    args.pr_number = pr_number
    mock_subm = {"number": 124, "packages": ["foo"]}
    mocker.patch("openqabot.giteasync.get_open_prs", return_value=[mocker.Mock()])
    mocker.patch(
        "openqabot.giteasync.get_submissions_from_open_prs",
        return_value=[EvaluatedPR(_gitea_amqp_pr(), submission=mock_subm)],
    )
    mocker.patch("openqabot.giteasync.update_skipped_warnings")
    mock_update = mocker.patch("openqabot.giteasync.update_submission", return_value=0)
    mock_sync = mocker.patch("openqabot.giteasync.update_submissions", return_value=0)

    assert GiteaSync(args)() == 0
    if full_sync:
        mock_sync.assert_called_once_with([mock_subm], params={"type": "git"}, retry=args.retry)
        mock_update.assert_not_called()
    else:
        mock_update.assert_called_once_with(mock_subm, retry=args.retry)
        mock_sync.assert_not_called()


def _gitea_amqp_pr() -> PullRequest:
    pr = PullRequest.from_json({
        "number": 123,
        "state": "open",
        "url": "https://src.suse.de/owner/repo/pulls/123",
        "base": {"repo": {"full_name": "products/SLFO", "name": "SLFO"}},
    })
    assert pr is not None
    return pr


def test_gitea_sync_amqp(args: SimpleNamespace, mocker: MockerFixture, caplog: pytest.LogCaptureFixture) -> None:
    args.skip_initial_sync = True
    args.amqp = True
    mocker.patch("openqabot.giteasync.AMQPListener")
    run_gitea_sync(mocker, caplog, args)

    mock_subm = {"number": 42, "packages": ["foo"]}
    evaluated = EvaluatedPR(_gitea_amqp_pr(), submission=mock_subm)
    mocker.patch("openqabot.giteasync.make_submission_from_gitea_pr", return_value=evaluated)
    mock_update = mocker.patch("openqabot.giteasync.update_submission", return_value=0)
    mock_sync = mocker.patch("openqabot.giteasync.update_submissions")
    mock_notify = mocker.patch("openqabot.giteasync.update_skipped_warnings")
    sync = GiteaSync(args)
    message = {
        "action": "opened",
        "pull_request": {"id": 42, "number": 123, "base": {"repo": {"full_name": "products/SLFO"}}},
    }
    # check successful code path, a single PR must not be synced as the whole project
    sync._on_amqp_message(message, "suse.src.*.pull_request.opened")  # ruff: ignore[private-member-access]
    mock_update.assert_called_once_with(mock_subm, retry=args.retry)
    mock_sync.assert_not_called()
    mock_notify.assert_called_once_with([evaluated], sync.gitea_token, dry=False)
    mock_update.reset_mock()
    mock_notify.reset_mock()

    # check dry run
    args.dry = True
    sync = GiteaSync(args)
    sync._on_amqp_message(message, "suse.src.*.pull_request.opened")  # ruff: ignore[private-member-access]

    # check wrong PR does nothing
    sync._on_amqp_message(  # ruff: ignore[private-member-access]
        {"action": "opened", "pull_request": {"id": 42, "number": 123, "base": {"repo": {"full_name": "wrong/repo"}}}},
        "suse.src.*.pull_request.opened",
    )
    mock_update.assert_not_called()


def test_gitea_sync_amqp_warns_about_skipped_pr(
    args: SimpleNamespace, mocker: MockerFixture, caplog: pytest.LogCaptureFixture
) -> None:
    args.skip_initial_sync = True
    args.amqp = True
    mocker.patch("openqabot.giteasync.AMQPListener")
    run_gitea_sync(mocker, caplog, args)

    evaluated = EvaluatedPR(_gitea_amqp_pr(), skipped=SkipReason("No packages found"))
    mocker.patch("openqabot.giteasync.make_submission_from_gitea_pr", return_value=evaluated)
    mock_notify = mocker.patch("openqabot.giteasync.update_skipped_warnings")
    mock_update = mocker.patch("openqabot.giteasync.update_submissions")
    sync = GiteaSync(args)

    message = {
        "action": "opened",
        "pull_request": {"id": 42, "number": 123, "base": {"repo": {"full_name": "products/SLFO"}}},
    }
    sync._on_amqp_message(message, "suse.src.*.pull_request.opened")  # ruff: ignore[private-member-access]

    mock_notify.assert_called_once_with([evaluated], sync.gitea_token, dry=False)
    mock_update.assert_not_called()


def test_gitea_sync_with_list_project(args: SimpleNamespace) -> None:
    args.gitea_project = ["products/SLFO", "products/SLFO_Kernel"]
    sync = GiteaSync(args)
    assert sync.gitea_projects == ["products/SLFO", "products/SLFO_Kernel"]


def test_gitea_sync_fails_without_updating_dashboard_when_prs_cannot_be_fetched(
    args: SimpleNamespace, mocker: MockerFixture
) -> None:
    mocker.patch(
        "openqabot.loader.gitea.iter_gitea_items",
        side_effect=requests.exceptions.ConnectionError("Gitea unreachable"),
    )
    mock_sync = mocker.patch("openqabot.giteasync.update_submissions")

    with pytest.raises(FetchPullRequestsError, match="open PRs of products/SLFO from Gitea: Gitea unreachable"):
        GiteaSync(args)()
    mock_sync.assert_not_called()
