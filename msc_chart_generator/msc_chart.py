from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from enum import Enum
from time import sleep
from typing import Dict, List, Optional, Tuple

from github import Github
from github.GithubException import GithubException
from plotly import graph_objects as go
from progress.bar import Bar

# GraphQL timeline event types that actually affect MSC state (see
# _get_msc_state_at_time). UnlabeledEvent is fetched by neither query since
# the REST version never used its label either, so it never affected state.
_ISSUE_TIMELINE_QUERY = """
query($owner: String!, $name: String!, $cursor: String) {
  repository(owner: $owner, name: $name) {
    issues(first: 50, after: $cursor, labels: ["proposal"], orderBy: {field: CREATED_AT, direction: ASC}) {
      pageInfo { hasNextPage endCursor }
      nodes {
        createdAt
        timelineItems(first: 250, itemTypes: [LABELED_EVENT, CLOSED_EVENT, REOPENED_EVENT]) {
          nodes {
            __typename
            ... on LabeledEvent { createdAt label { name } }
            ... on ClosedEvent { createdAt }
            ... on ReopenedEvent { createdAt }
          }
        }
      }
    }
  }
}
"""

_PULL_REQUEST_TIMELINE_QUERY = """
query($owner: String!, $name: String!, $cursor: String) {
  repository(owner: $owner, name: $name) {
    pullRequests(first: 50, after: $cursor, labels: ["proposal"], orderBy: {field: CREATED_AT, direction: ASC}) {
      pageInfo { hasNextPage endCursor }
      nodes {
        createdAt
        timelineItems(first: 250, itemTypes: [LABELED_EVENT, CLOSED_EVENT, REOPENED_EVENT, MERGED_EVENT]) {
          nodes {
            __typename
            ... on LabeledEvent { createdAt label { name } }
            ... on ClosedEvent { createdAt }
            ... on ReopenedEvent { createdAt }
            ... on MergedEvent { createdAt }
          }
        }
      }
    }
  }
}
"""

_GRAPHQL_TYPENAME_TO_EVENT = {
    "LabeledEvent": "labeled",
    "ClosedEvent": "closed",
    "ReopenedEvent": "reopened",
    "MergedEvent": "merged",
}


def _parse_graphql_datetime(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


@dataclass
class _MSC:
    """A minimal stand-in for a PyGithub Issue, holding only what the chart needs."""

    created_at: datetime
    is_pull_request: bool
    events: List[Tuple[str, datetime, Optional[str]]] = field(default_factory=list)


class ChartType(Enum):
    PIE = 1
    STACKED_AREA = 2


class MSCState(Enum):
    NEW = 1
    FCP = 2
    MERGED = 3
    POSTPONED = 4
    CLOSED = 5


class MSCChart(object):
    """A chart representing Matrix Spec Changes

    Args:
        pygithub: A pygithub Github object for the library to use. If not set, github_token
            must be set instead
        github_token: A github auth token to perform API queries with
        print_progress: Whether to print progress of chart generation to stdout
    """

    def __init__(
        self,
        pygithub: Optional[Github] = None,
        github_token: Optional[str] = None,
        print_progress: bool = True,
    ):
        self.print_progress = print_progress

        if pygithub:
            g = pygithub
        elif github_token:
            g = Github(github_token)
        else:
            raise Exception(
                "Either pygithub or github_token must be set when initializing MSCChart"
            )

        # Create a Github instance. The token only needs read:public_repo
        self._owner = "matrix-org"
        self._name = "matrix-spec-proposals"
        self._requester = g.requester
        self.repository = g.get_repo(f"{self._owner}/{self._name}")

    def generate(self, type: ChartType, filepath: str):
        """Generate the chart

        Args:
            type: The type of chart to generate
            filepath: Where to place the generated chart
        """
        # Choose which chart type to generate
        if type == ChartType.PIE:
            self._generate_msc_pie_chart(filepath)
        elif type == ChartType.STACKED_AREA:
            self._generate_stacked_area_chart(filepath)

    def _fetch_mscs_via_graphql(
        self, query: str, connection_name: str, is_pull_request: bool
    ) -> List[_MSC]:
        """Paginates a GraphQL issues/pullRequests connection, pulling each node's
        timeline events in the same request instead of one REST call per MSC."""
        mscs = []
        cursor = None
        while True:
            try:
                _, response = self._requester.graphql_query(
                    query,
                    {"owner": self._owner, "name": self._name, "cursor": cursor},
                )
            except GithubException as e:
                if e.status == 403:
                    if self.print_progress:
                        print("\nHit Ratelimit. Waiting 1 minute...")
                    sleep(60)
                    continue
                raise

            connection = response["data"]["repository"][connection_name]
            for node in connection["nodes"]:
                events = [
                    (
                        _GRAPHQL_TYPENAME_TO_EVENT[item["__typename"]],
                        _parse_graphql_datetime(item["createdAt"]),
                        item.get("label", {}).get("name"),
                    )
                    for item in node["timelineItems"]["nodes"]
                ]
                mscs.append(
                    _MSC(
                        created_at=_parse_graphql_datetime(node["createdAt"]),
                        is_pull_request=is_pull_request,
                        events=events,
                    )
                )

            page_info = connection["pageInfo"]
            if not page_info["hasNextPage"]:
                return mscs
            cursor = page_info["endCursor"]

    def _generate_stacked_area_chart(self, filepath: str):
        """Generates a historical stacked area chart of msc status"""

        bar = Bar("Grabbing MSCs and their events via GraphQL...", max=2)
        mscs = self._fetch_mscs_via_graphql(
            _ISSUE_TIMELINE_QUERY, "issues", is_pull_request=False
        )
        bar.next()
        mscs += self._fetch_mscs_via_graphql(
            _PULL_REQUEST_TIMELINE_QUERY, "pullRequests", is_pull_request=True
        )
        bar.next()
        bar.finish()
        mscs.sort(key=lambda msc: msc.created_at)

        if self.print_progress:
            print("Got", sum(len(msc.events) for msc in mscs), "total events")

        # There are some MSCs that date all the way back to 2014. These skew the chart a bit,
        # so lop those off
        outlier_threshold = datetime.fromisoformat("2018-04-29T00:00:00Z")

        # Generate list of weeks since the first msc
        weeks = []
        t = mscs[0].created_at

        while t < datetime.now(timezone.utc):
            if t > outlier_threshold:
                # Add t to our list of weeks
                weeks.append(t)

            # Move forward by three weeks
            t = t + timedelta(weeks=1)

        # And calculate it for today
        weeks.append(datetime.now(timezone.utc))

        # Get the count of each MSC type at a given week
        new_mscs = []
        fcp_mscs = []
        closed_mscs = []
        merged_mscs = []

        bar = Bar("Processing MSC state snapshots...", max=len(weeks))
        for week in weeks:
            new_msc_count = 0
            fcp_msc_count = 0
            closed_msc_count = 0
            merged_msc_count = 0
            for msc in mscs:
                msc_state = self._get_msc_state_at_time(
                    msc.is_pull_request, msc.events, week
                )

                if msc_state == MSCState.NEW:
                    new_msc_count += 1
                elif msc_state == MSCState.FCP:
                    fcp_msc_count += 1
                elif msc_state == MSCState.CLOSED:
                    closed_msc_count += 1
                elif msc_state == MSCState.MERGED:
                    merged_msc_count += 1

            # Note down all counts for this week
            new_mscs.append(new_msc_count)
            fcp_mscs.append(fcp_msc_count)
            closed_mscs.append(closed_msc_count)
            merged_mscs.append(merged_msc_count)

            if self.print_progress:
                bar.next()
        if self.print_progress:
            bar.finish()

        str_weeks = [dt.strftime("%d-%m-%Y") for dt in weeks]

        fig = go.Figure()
        fig.add_trace(
            go.Scatter(
                x=str_weeks,
                y=merged_mscs,
                hoverinfo="x+y",
                mode="lines",
                name="Merged",
                line=dict(width=0.5, color="#6f42c1"),
                stackgroup="one",
            )
        )
        fig.add_trace(
            go.Scatter(
                x=str_weeks,
                y=closed_mscs,
                hoverinfo="x+y",
                mode="lines",
                name="Closed",
                line=dict(width=0.5, color="#ce303d"),
                stackgroup="one",
            )
        )
        fig.add_trace(
            go.Scatter(
                x=str_weeks,
                y=fcp_mscs,
                hoverinfo="x+y",
                mode="lines",
                name="FCP",
                line=dict(width=0.5, color="yellow"),
                stackgroup="one",
            )
        )
        fig.add_trace(
            go.Scatter(
                x=str_weeks,
                y=new_mscs,
                hoverinfo="x+y",
                mode="lines",
                name="New",
                line=dict(width=0.5, color="#28a745"),
                stackgroup="one",
            )
        )

        # Add a nice title
        fig.update_layout(
            title={
                "text": "Matrix Spec Change Proposals",
                "y": 0.95,
                "x": 0.5,
                "xanchor": "center",
                "yanchor": "top",
            },
            font=dict(family="Arial", size=18, color="#222222",),
        )
        fig.write_image(filepath)

    def _get_msc_state_at_time(
        self,
        is_pull_request: bool,
        msc_events: List[Tuple[str, datetime, Optional[str]]],
        dt: datetime,
    ) -> MSCState:
        """Given a datetime, get the state of an MSC at that time

        Args:
            is_pull_request: Whether the MSC is filed as a pull request rather than
                a plain issue.
            msc_events: A cached list of (event_type, created_at, label_name) tuples
                fetched via GraphQL, sorted chronologically.
            dt: The threshold at which to stop processing issue events, thus giving you the
                state of an MSC at this given time.
        """
        # Iterate through MSC events and calculate the current state of the issue at a given
        # time
        # Initially assume it doesn't exist. Change the state as we iterate through events
        state = {
            "prev_state": None,
            "state": None,
        }  # type: Dict[str, Optional[MSCState]]
        finished_fcp = False

        def update_state(new_state: MSCState):
            state["prev_state"] = state["state"]
            state["state"] = new_state

        disposition_state = None
        is_closed = False
        has_label_merged = False
        rejected_or_abandoned = False
        for event_type, created_at, label_name in msc_events:
            if created_at > dt:
                # We've reached our datetime threshold
                break

            # Classify the event
            if label_name:
                # This is a label event
                if label_name == "proposal":
                    update_state(MSCState.NEW)
                elif label_name == "final-comment-period":
                    update_state(MSCState.FCP)
                elif label_name == "disposition-merge":
                    disposition_state = MSCState.MERGED
                elif label_name == "disposition-close":
                    disposition_state = MSCState.CLOSED
                elif label_name == "disposition-postpone":
                    disposition_state = MSCState.POSTPONED
                # Some issues have this silly label
                # i.e https://github.com/matrix-org/matrix-doc/issues/1466
                elif label_name == "merged":
                    update_state(MSCState.MERGED)
                    has_label_merged = True
                elif label_name == "finished-final-comment-period":
                    # Prevent issues which have finished FCP but associated PRs have not
                    # merged yet to not get stuck in FCP state forever.
                    # i.e https://github.com/matrix-org/matrix-doc/issues/1219
                    update_state(
                        disposition_state if disposition_state else MSCState.NEW
                    )
                    finished_fcp = True
                elif label_name == "abandoned" or label_name == "rejected":
                    update_state(MSCState.CLOSED)
            elif event_type == "reopened":
                # TODO: What does mscbot-python do in this case? New or previous state?
                update_state(state["prev_state"])
                is_closed = False
            elif event_type == "closed":
                # The MSC was closed
                if is_pull_request:
                    if state != MSCState.MERGED:
                        update_state(MSCState.CLOSED)
                # Issues that are closed count as closed MSCs
                else:
                    if has_label_merged:
                        update_state(MSCState.MERGED)
                    else:
                        update_state(MSCState.CLOSED)
            elif event_type == "merged":
                # The MSC was merged
                if finished_fcp:
                    update_state(MSCState.MERGED)

            if is_closed and rejected_or_abandoned:
                update_state(MSCState.CLOSED)

        return state["state"]

    def _generate_msc_pie_chart(self, filepath: str):
        # Get total number of {closed, open, merged, postponed, fcp} MSCs
        fcp_mscs = self.repository.get_issues(
            state="open", labels=["proposal", "final-comment-period"],
        ).totalCount
        open_mscs = (
            self.repository.get_issues(state="open", labels=["proposal"]).totalCount
            - fcp_mscs
        )
        closed_mscs = self.repository.get_issues(
            state="closed", labels=["proposal", "rejected"],
        ).totalCount
        postponed_mscs = self.repository.get_issues(
            state="open",
            labels=[
                "proposal",
                "finished-final-comment-period",
                "disposition-postpone",
            ],
        ).totalCount
        merged_mscs = (
            self.repository.get_issues(state="closed", labels=["proposal"],).totalCount
            - closed_mscs
            - postponed_mscs
        )

        # Create the pie chart
        labels = ["Open", "Merged", "Closed", "FCP", "Postponed"]
        colors = ["#28a745", "#6f42c1", "#ce303d", "yellow", "grey"]
        values = [open_mscs, merged_mscs, closed_mscs, fcp_mscs, postponed_mscs]

        # Add the respective count to each label
        for idx, label in enumerate(labels):
            labels[idx] = f"{label} ({values[idx]})"

        fig = go.Figure(
            data=[
                go.Pie(
                    labels=labels,
                    values=values,
                    sort=False,  # Use order of lists above instead of sorting by size
                )
            ],
        )
        # Make a nice title
        fig.update_layout(
            title={
                "text": "Matrix Spec Change Proposals",
                "y": 0.95,
                "x": 0.5,
                "xanchor": "center",
                "yanchor": "top",
            },
            font=dict(family="Arial", size=18, color="#222222",),
        )
        fig.update_traces(
            hoverinfo="label+percent",
            textinfo="value",
            textfont_size=20,
            marker=dict(colors=colors, line=dict(color="#000000", width=2)),
        )
        fig.write_image(filepath)
