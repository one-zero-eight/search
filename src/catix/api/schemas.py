"""The request and response models of the API: the same JSON as the search service had before Catix replaced it."""

from datetime import datetime
from enum import StrEnum
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Discriminator, Field, PrivateAttr

from catix.attachments import AttachmentInfo
from catix.common.citations import AnswerSource, ArchiveDocument


class InfoSources(StrEnum):
    moodle = "moodle"
    eduwiki = "eduwiki"
    clubs = "clubs"
    campuslife = "campuslife"
    hotel = "hotel"
    maps = "maps"
    residents = "residents"
    resources = "resources"
    chats = "chats"


ALL_SOURCES = list(InfoSources)


class Resources(StrEnum):
    innohassle = "innohassle"
    myuni = "myuni"
    ithelp = "ithelp"
    academic_calendar = "academic_calendar"
    psychologist = "psychologist"
    university_events = "university_events"
    university_store = "university_store"


class PdfLocation(BaseModel):
    page_index: int
    "Page index in the PDF file. Starts from 1."


class MoodleSourceBase(BaseModel):
    display_name: str = "-"
    "Display name of the resource."
    breadcrumbs: list[str] = ["Moodle"]
    "Breadcrumbs to the resource."
    link: str
    "Anchor URL to the resource on Moodle."


class MoodleFileSource(MoodleSourceBase):
    type: Literal["moodle-file"] = "moodle-file"
    resource_preview_url: str | None = None
    "URL to get the preview of the resource."
    resource_download_url: str | None = None
    "URL to download the resource."
    preview_location: PdfLocation | None = None


class MoodleUrlSource(MoodleSourceBase):
    type: Literal["moodle-url"] = "moodle-url"
    url: str
    "URL of the resource"


class MoodleUnknownSource(MoodleSourceBase):
    type: Literal["moodle-unknown"] = "moodle-unknown"


class SiteBaseSource(BaseModel):
    display_name: str = "-"
    url: str
    preview_text: str




class EduwikiSource(SiteBaseSource):
    type: Literal[InfoSources.eduwiki] = InfoSources.eduwiki
    breadcrumbs: list[str] = ["EduWiki"]
    archive_document: ArchiveDocument | None = None


class CampusLifeSource(SiteBaseSource):
    type: Literal[InfoSources.campuslife] = InfoSources.campuslife
    breadcrumbs: list[str] = ["Campus life"]


class HotelSource(SiteBaseSource):
    type: Literal[InfoSources.hotel] = InfoSources.hotel
    breadcrumbs: list[str] = ["Hotel"]


class ResidentsSource(SiteBaseSource):
    type: Literal[InfoSources.residents] = InfoSources.residents
    breadcrumbs: list[str] = ["Residents"]


class ClubsSource(SiteBaseSource):
    type: Literal[InfoSources.clubs] = InfoSources.clubs
    breadcrumbs: list[str] = ["Clubs"]


class MapsSource(SiteBaseSource):
    type: Literal[InfoSources.maps] = InfoSources.maps
    breadcrumbs: list[str] = ["Maps"]


class ResourcesSource(SiteBaseSource):
    type: Literal[InfoSources.resources] = InfoSources.resources
    resource_type: Resources
    breadcrumbs: list[str] = ["Resources"]


class ChatSource(BaseModel):
    """A message of a university chat the asker may see."""

    type: Literal[InfoSources.chats] = InfoSources.chats
    display_name: str = "-"
    "Title of the chat."
    breadcrumbs: list[str] = ["Chats"]
    url: str | None = None
    "Link to the message, when it has one."
    preview_text: str
    author: str | None = None
    date: datetime | None = None
    official: bool = False
    "True only for a chat an admin marked as the university's official one."


Sources = Annotated[
    EduwikiSource
    | CampusLifeSource
    | HotelSource
    | ClubsSource
    | MapsSource
    | MoodleFileSource
    | MoodleUrlSource
    | MoodleUnknownSource
    | ResidentsSource
    | ResourcesSource
    | ChatSource,
    Discriminator("type"),
]


class SearchResponse(BaseModel):
    score: float | list[float] | None = None
    "Score of the search response. Multiple scores if was an aggregation of multiple chunks. Optional."
    source: Sources
    "Relevant source for the search."


class SearchResponses(BaseModel):
    searched_for: str
    "Text that was searched for."
    responses: list[SearchResponse]
    "Responses to the search query."
    search_query_id: str | None = None
    "Assigned search query index"


class CalendarEventOffer(BaseModel):
    id: str
    "Pass it to POST /users/my-calendar/events/{proposal_id} to add the event to the user's calendar (as long as the chat exists)."
    title: str
    starts_at: datetime
    "Start; for an all-day event the day (its time means nothing)."
    ends_at: datetime | None = None
    end_suggested: bool = False
    "The end is an explicit 90-minute proposal, not a source-provided duration."
    all_day: bool = False
    "The answer names the day only, not the time."
    room: str | None = None
    source_url: str | None = None
    "Where the event comes from (a message of a chat)."
    added: bool = False
    "The user's calendar has the event already (in a chat's history; an event removed from the calendar is offered again)."


class AddedCalendarEvent(BaseModel):
    proposal_id: str
    title: str
    "The title of the event as it is in the calendar."


class AskOption(BaseModel):
    value: str
    "What is sent back in `ActionEdit.values`."
    label: str | None = None
    "How to show it; none: the site names the value itself."


class AskField(BaseModel):
    name: str
    "The argument's name, the key of `ActionEdit.values`."
    label: str | None = None
    "How the site names the field (the assistant's words for a request_details form); none: the site names it by `name`."
    kind: Literal["text", "textarea", "date", "time", "number", "select"]
    value: str
    "The current value as text; empty when the argument is not set."
    required: bool
    max_length: int | None = None
    options: list[AskOption] | None = None
    "The values a `select` field may take, in order; the site shows them as a list."


class AskAction(BaseModel):
    name: str
    "The tool of the agent that asks: `call_api_tool`, `add_to_ai_calendar`, `leave_feedback`, ..."
    target: str = ""
    "The operation: `rooms_book_room`, `music_book_music_room`, `account_cancel_booking`, ...: `name`, or for `call_api_tool` the service operation."
    args: dict[str, Any] = Field(default_factory=dict)
    "The arguments of the operation as the assistant chose them: the site shows them in its own language."
    fields: list[AskField] = Field(default_factory=list)
    "The arguments the user may change before approving."
    details: dict[str, str] | None = None
    "What the action is about, read by the server, for the site to show instead of ids: for `account_cancel_booking` the booking's `title`, `starts_at`, `ends_at` (RFC 3339) and `place`."


class AskApproval(BaseModel):
    id: str
    "Which wait this is: pass it as `approval_id` of the decision, so that it is not taken for a later one."
    actions: list[AskAction]
    "What the assistant is about to do for the user in InNoHassle. Nothing is done before the user decides: POST /ask/{chat_id}/decision."


class SignupSelection(BaseModel):
    """Only explicit user choices; target IDs and dates remain server-owned."""

    model_config = ConfigDict(extra="forbid", strict=True)

    booking_title: str | None = Field(None, max_length=100, pattern=r"\S")
    time_from: str | None = Field(None, pattern=r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$")
    time_to: str | None = Field(None, pattern=r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$")


class MusicBookingWindow(BaseModel):
    starts_at: datetime
    ends_at: datetime
    latest_start_at: datetime
    max_duration_minutes: int
    duration_minutes: int | None = None
    step_minutes: Literal[30] = 30


class SignupOffer(BaseModel):
    """A verified service target; an external URL is a link, never consent to a write."""

    id: str
    service: Literal["events", "sport", "rooms", "music"]
    title: str
    booking_title: str | None = None
    music_window: MusicBookingWindow | None = None
    starts_at: datetime
    ends_at: datetime | None = None
    all_day: bool = False
    location: str | None = None
    source_url: str | None = None
    external_url: str | None = None
    status: Literal["available", "confirmed", "refused", "unknown"] = "available"
    message: str | None = None
    expires_at: datetime


class AskResponses(BaseModel):
    _signup_targets: dict = PrivateAttr(default_factory=dict)
    signup_offers: list[SignupOffer] = []
    query: str
    answer: str
    attachments: list[AttachmentInfo] = []
    "Private files attached to this question, also retained through approval and in chat history."
    chat_id: str | None = None
    "Assigned chat index"
    ask_query_id: str | None = None
    "Feedback ID for a completed answer. Absent for searches, pending approvals and some historical answers."
    sources: list[AnswerSource] = []
    "Numbered sources cited by the answer, in citation order."
    calendar_events: list[CalendarEventOffer] = []
    "Upcoming events the answer names (an exam, a deadline), offered for the user's calendar: a button each."
    messages: list
    "Chat history for llm (do not show on frontend). Empty in a chat's history (GET /ask/chats/{chat_id})."
    feedback: Literal["like", "dislike"] | None = None
    "The user's 👍 (`like`) or 👎 (`dislike`) on the answer, in a chat's history."
    feedback_comment: str | None = None
    "What the user said of the answer with their vote, in a chat's history."
    approval: AskApproval | None = None
    "The answer is not there yet: the assistant waits for the user's decision on these actions (`answer` says so). The decision "
    "(POST /ask/{chat_id}/decision) gives the answer; a new question in the chat instead drops them undone."
    search: SearchResponses | None = None
    "A plain search of the knowledge base kept in the chat (POST /ask/search), not an answer of the assistant: `answer` is empty and `search` holds the cards as GET /search/search gives them."
    guardrail: Literal["blocked", "paused"] | None = None
    "How the guardrail treated the question, for the site's reaction: `blocked` (refused as an attack, abuse or spam) or `paused` (the user's access is paused after repeated violations); `answer` is then the refusal itself. Kept in a chat's history."
    paused_until: datetime | None = None
    "When the user's pause ends, if this answer put them on one (the fifth stopped message) or says they are on it (`guardrail` is `paused`): the site keeps the message box closed until then. Kept in a chat's history, where it may be long past."


class AskPause(BaseModel):
    paused_until: datetime | None = None
    "When the user's pause ends, or null when they are not paused: it covers the whole assistant, every chat of the user."


class AskChat(BaseModel):
    chat_id: str
    title: str
    "The first question of the chat."
    created_at: datetime
    updated_at: datetime
    "When the last answer was given."
    answer_count: int = 0
    "How many answers and searches the chat holds: the site compares it with what the user has seen, to mark a chat answered while they were away."
    answering: bool = False
    "A question of the chat is being answered or waits for its turn; the site reads the chat again until it is false, then the answer is in `answers` (or not, when it failed or was cancelled)."


class AskChatHistory(AskChat):
    answers: list[AskResponses]
    "The questions with their answers and the searches made in the chat (`search` set), the oldest first, as POST /ask/ and POST /ask/search gave them, with the user's votes."
    waiting: AskResponses | None = None
    "The last question, when the assistant waits for the user's decision on its `approval` (POST /ask/{chat_id}/decision)."
    asking: list[str] = []
    "The questions being answered or waiting for their turn, the oldest first: they are not in `answers` yet."


class ActionEdit(BaseModel):
    index: int = Field(ge=0)
    "The position of the action in `approval.actions`."
    values: dict[str, str]
    "The new text of the changed fields (`AskAction.fields`); an empty text clears an optional one."


class AskDecision(BaseModel):
    decision: Literal["approve", "reject"]
    "Do the actions of the chat's `approval` (approve) or not (reject)."
    edits: list[ActionEdit] = Field(default_factory=list, max_length=20)
    "Changes of the actions' arguments, with `approve`: the action is done as changed (422 when a change does not hold)."
    approval_id: str | None = None
    "The `id` of the approval decided on; when it is not the one waiting, nothing is done (409)."


class ActResponses(BaseModel):
    query: str
    answer: str
    act_query_id: str | None = None
    "Assigned act query index"
    tool_calls: list
    "Which tools were used."
    messages: list
    "Chat history for llm (do not show on frontend)."
