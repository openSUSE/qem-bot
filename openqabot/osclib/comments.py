# Copyright SUSE LLC
# SPDX-License-Identifier: GPL-2.0+
"""OSC comments handling."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import Any

from lxml import etree  # ty: ignore[missing-module-member]
from osc.connection import http_DELETE, http_GET, http_POST
from osc.core import makeurl


def comment_as_dict(comment_element: etree.Element) -> dict[str, Any]:
    """Convert an XML element comment into a dictionary.

    :param comment_element: XML element that store a comment.
    :returns: A Python dictionary object.
    """
    return {
        "who": comment_element.get("who"),
        "when": datetime.strptime(comment_element.get("when"), "%Y-%m-%d %H:%M:%S %Z").astimezone(UTC),
        "id": comment_element.get("id"),
        "parent": comment_element.get("parent", None),
        "comment": comment_element.text,
    }


def add_marker(comment: str, bot: str, info: dict[str, Any] | None = None) -> str:
    """Add bot marker to comment that can be used to find comment."""
    info_str = ""
    if info:
        infos = ["=".join((str(key), str(value))) for key, value in info.items()]
        info_str = " " + " ".join(infos)

    marker = f"<!-- {bot}{info_str} -->"
    return marker + "\n\n" + comment


def truncate(comment: str, suffix: str = "...", length: int = 65535) -> str:
    """Truncate a comment to a specific length, preserving markdown pre tags."""
    # Handle very short length by dropping suffix and just chopping comment.
    if length <= len(suffix) + len("\n</pre>"):
        return comment[:length]
    if len(comment) <= length:
        return comment

    # Determine the point at which to end by leaving room for suffix.
    end = length - len(suffix)
    if comment.find("<pre>", 0, end) != -1:
        # For the sake of simplicity leave space for closing pre tag even if
        # after truncation it may no longer be necessary. Otherwise, it
        # requires recursion with some fun edge cases.
        end -= len("\n</pre>")

    # Check for the end location landing inside a pre tag and correct by
    # moving in front of the tag. Landing on the ends is a noop.
    pre_index = max(
        comment.rfind("<pre>", end - 4, end + 4),
        comment.rfind("</pre>", end - 5, end + 5),
    )
    if pre_index != -1:
        end = pre_index

    comment = comment[:end]

    # Check for unbalanced pre tag and add a closing tag.
    if comment.count("<pre>") > comment.count("</pre>"):
        suffix += "\n</pre>"

    return comment + suffix


class OscCommentsValueError(ValueError):
    """Raised when an invalid value is provided to OscComments."""

    def __init__(self) -> None:
        """Initialize the OscCommentsValueError class."""
        super().__init__("Please, set request_id, project_name or / and package_name to add a comment.")


class OscCommentsEmptyError(ValueError):
    """Raised when a comment is empty."""

    def __init__(self) -> None:
        """Initialize the OscCommentsEmptyError class."""
        super().__init__("Empty comment.")


COMMENT_MARKER_REGEX = re.compile(r"<!-- (?P<bot>[^ ]+)(?P<info>(?: [^= ]+=[^ ]+)*) -->")


def marker_of(body: str, bot: str) -> re.Match[str] | None:
    """Return the marker match of a comment body written by bot, or None."""
    match = COMMENT_MARKER_REGEX.match(body)
    return match if match and match.group("bot").lower() == bot.lower() else None


class CommentAPI:
    """Interface to OSC comments API."""

    def __init__(self, apiurl: str) -> None:
        """Initialize the CommentAPI class."""
        self.apiurl = apiurl

    def prepare_url(
        self,
        request_id: str | int | None = None,
        project_name: str | None = None,
        package_name: str | None = None,
        query: dict[str, Any] | None = None,
    ) -> str:
        """Prepare the URL to get/put comments in OBS.

        :param request_id: Request where to refer the comment.
        :param project_name: Project name where to refer comment.
        :param package_name: Package name where to refer the comment.
        :returns: Formated URL for the request.
        """
        if request_id:
            return makeurl(self.apiurl, ["comments", "request", str(request_id)], query)
        if project_name and package_name:
            return makeurl(self.apiurl, ["comments", "package", project_name, package_name], query)
        if project_name:
            return makeurl(self.apiurl, ["comments", "project", project_name], query)
        raise OscCommentsValueError

    def get_comments(
        self,
        request_id: str | int | None = None,
        project_name: str | None = None,
        package_name: str | None = None,
    ) -> dict[str, Any]:
        """Get the list of comments of an object in OBS.

        :param request_id: Request where to get comments.
        :param project_name: Project name where to get comments.
        :param package_name: Package name where to get comments.
        :returns: A list of comments (as a dictionary).
        """
        url = self.prepare_url(request_id, project_name, package_name)
        root = etree.parse(http_GET(url)).getroot()
        comments = {}
        for comment_element in root.findall("comment"):
            c = comment_as_dict(comment_element)
            comments[c["id"]] = c
        return comments

    @staticmethod
    def _parse_info(info_str: str) -> dict[str, str]:
        """Parse the info string from a comment marker."""
        if not (stripped := info_str.strip()):
            return {}
        return dict(pair.split("=") for pair in stripped.split())

    @staticmethod
    def _info_matches(info: dict[str, str], info_match: dict[str, Any] | None) -> bool:
        """Check if parsed info matches the criteria."""
        if not info_match:
            return True
        return all(value is None or info.get(key) == value for key, value in info_match.items())

    def comment_find(
        self,
        comments: dict[str, Any],
        bot: str,
        info_match: dict[str, Any] | None = None,
    ) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        """Return previous bot comments that match criteria."""
        # Case-insensitive for backwards compatibility.
        bot = bot.lower()
        for c in comments.values():
            if not (m := marker_of(c["comment"], bot)):
                continue

            info = self._parse_info(m.group("info"))
            if self._info_matches(info, info_match):
                return c, info

        return None, None

    @staticmethod
    def add_marker(comment: str, bot: str, info: dict[str, Any] | None = None) -> str:
        """Add bot marker to comment that can be used to find comment."""
        return add_marker(comment, bot, info)

    def add_comment(
        self,
        request_id: str | int | None = None,
        project_name: str | None = None,
        package_name: str | None = None,
        comment: str | None = None,
        parent_id: str | int | None = None,
    ) -> str:
        """Add a comment in an object in OBS.

        :param request_id: Request where to write a comment.
        :param project_name: Project name where to write a comment.
        :param package_name: Package name where to write a comment.
        :param comment: Comment to be published.
        :return: Comment id.
        """
        if not comment:
            raise OscCommentsEmptyError

        comment = self.truncate(comment.strip())

        query = {"parent_id": parent_id} if parent_id else {}
        url = self.prepare_url(request_id, project_name, package_name, query)
        return http_POST(url, data=comment)

    @staticmethod
    def truncate(comment: str, suffix: str = "...", length: int = 65535) -> str:
        """Truncate a comment to a specific length, preserving markdown pre tags."""
        return truncate(comment, suffix, length)

    def delete(self, comment_id: str | int) -> None:
        """Remove a comment object.

        :param comment_id: Id of the comment object.
        """
        url = makeurl(self.apiurl, ["comment", str(comment_id)])
        http_DELETE(url)

    def delete_children(self, comments: dict[str, Any]) -> dict[str, Any]:
        """Remove the comments that have no childs.

        :param comments dict of id->comment dict
        :return same hash without the deleted comments
        """
        parents = [comment["parent"] for comment in comments.values() if comment["parent"]]

        for comment in list(comments.values()):
            if comment["id"] not in parents:
                # Parent comments that have been removed are still returned
                # when children exist and are authored by _nobody_. Such
                # should not be deleted remotely, but only marked internally.
                if comment["who"] != "_nobody_":
                    self.delete(comment["id"])
                del comments[comment["id"]]

        return comments

    def delete_from(
        self,
        request_id: str | int | None = None,
        project_name: str | None = None,
        package_name: str | None = None,
    ) -> bool:
        """Remove the comments related with a request, project or package.

        :param request_id: Request where to remove comments.
        :param project_name: Project name where to remove comments.
        :param package_name: Package name where to remove comments.
        :return: Number of comments removed.
        """
        while comments := self.get_comments(request_id, project_name, package_name):
            comments = self.delete_children(comments)
        return True

    def delete_from_where_user(
        self,
        user: str,
        request_id: str | int | None = None,
        project_name: str | None = None,
        package_name: str | None = None,
    ) -> None:
        """Remove comments where @user is mentioned.

        This method is used to remove notifications when a request is
        removed or moved to another project.
        :param user: User name where the comment will be removed.
        :param request_id: Request where to remove comments.
        :param project_name: Project name where to remove comments.
        :param package_name: Package name where to remove comments.
        :return: Number of comments removed.
        """
        for comment in list(self.get_comments(request_id, project_name, package_name).values()):
            if comment["who"] == user:
                self.delete(comment["id"])
