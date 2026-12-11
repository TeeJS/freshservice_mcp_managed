import os
import re   
import httpx
import logging
import base64
import json
import urllib.parse
from datetime import date, timedelta
from html import escape as html_escape
from typing import Optional, Dict, Union, Any, List, Literal
import uvicorn
from mcp import types
from mcp.server.fastmcp import FastMCP
from enum import IntEnum, Enum
from pydantic import BaseModel, Field

from . import oauth
from . import per_user


from dotenv import load_dotenv 
load_dotenv()


# Set up logging
logging.basicConfig(level=logging.INFO)


# Create MCP INSTANCE
MCP_PORT = int(os.getenv("MCP_PORT", "8080"))
mcp = FastMCP("freshservice_mcp_managed", host="0.0.0.0", port=MCP_PORT)


# API CREDENTIALS
FRESHSERVICE_DOMAIN = os.getenv("FRESHSERVICE_DOMAIN")
FRESHSERVICE_APIKEY = os.getenv("FRESHSERVICE_APIKEY")

# KEY MODE
# "shared" (default): every call uses FRESHSERVICE_APIKEY.
# "per-user": no shared key; each call uses the caller's own key, read from
# Open WebUI with the login token it sends (tool server Auth: Session).
# Read at import because it decides which tools register.
KEY_MODE = (os.getenv("FRESHSERVICE_KEY_MODE") or per_user.MODE_SHARED).strip().lower()

# OUTPUT MODE
# "full" (default): every tool returns Freshservice's records as they are.
# "compact": ticket lists return short records (see COMPACT_TICKET_FIELDS plus a
# 500-character preview of the first message), and single tickets and
# conversations lose the HTML copy of their text. Everything else is untouched.
# A local model with a 262k-token window cannot read a page of 30 full records
# (about 255k tokens, almost all of it the HTML copy); a compact page is ~8k.
OUTPUT_FULL = "full"
OUTPUT_COMPACT = "compact"
OUTPUT_MODES = (OUTPUT_FULL, OUTPUT_COMPACT)
OUTPUT_MODE = (os.getenv("FRESHSERVICE_OUTPUT") or OUTPUT_FULL).strip().lower()

# The fields a compact ticket keeps, in this order, plus "description_preview".
COMPACT_TICKET_FIELDS = (
    "id", "type", "subject", "status", "status_name", "priority",
    "requester_id", "responder_id", "group_id", "workspace_id",
    "category", "sub_category", "item_category",
    "created_at", "updated_at", "due_by",
)
PREVIEW_CHARS = 500
FIELDS_ALL = "all"
_WHITESPACE = re.compile(r"\s+")


def compact_output() -> bool:
    return OUTPUT_MODE == OUTPUT_COMPACT


def _preview(text: Any) -> str:
    """The first PREVIEW_CHARS characters of a message, whitespace collapsed."""
    return _WHITESPACE.sub(" ", str(text or "")).strip()[:PREVIEW_CHARS]


def compact_ticket(ticket: Dict[str, Any]) -> Dict[str, Any]:
    """A ticket reduced to what identifies it and says where it stands."""
    record = {field: ticket.get(field) for field in COMPACT_TICKET_FIELDS}
    record["description_preview"] = _preview(ticket.get("description_text"))
    return record


def _fields_error(fields: Optional[str]) -> Optional[Dict[str, str]]:
    if fields is None or fields == FIELDS_ALL:
        return None
    return {"error": f"fields must be '{FIELDS_ALL}' or left out."}


def _compact_ticket_list(payload: Any, fields: Optional[str]) -> Any:
    """Shrink the "tickets" list of a list response when compact output is on."""
    if not compact_output() or fields == FIELDS_ALL or not isinstance(payload, dict):
        return payload
    tickets = payload.get("tickets")
    if not isinstance(tickets, list):
        return payload
    return {**payload, "tickets": [compact_ticket(t) if isinstance(t, dict) else t for t in tickets]}


def _without_html(record: Any, html_field: str) -> Any:
    """Drop the HTML copy of a record's text when compact output is on; the plain text stays."""
    if not compact_output() or not isinstance(record, dict):
        return record
    return {k: v for k, v in record.items() if k != html_field}


# TEXT SEARCH
# Freshservice's filter API cannot match text or category, so search_tickets
# reads a date window page by page and keeps the tickets whose subject or
# plain-text description contains every word. Only the matches go back to the
# model, as compact records.
SEARCH_PAGE_SIZE = 30            # what /api/v2/tickets/filter returns per page
SEARCH_PAGES_DEFAULT = 20
SEARCH_PAGES_MAX = 40
SEARCH_MATCH_CAP = 100


def _search_terms(words: Optional[str]) -> List[str]:
    """'"andria fox" Titan' -> ['andria fox', 'titan']: quoted phrases kept whole, all lower-cased."""
    terms = []
    for phrase, word in re.findall(r'"([^"]*)"|(\S+)', words or ""):
        term = _WHITESPACE.sub(" ", phrase or word).strip().lower()
        if term:
            terms.append(term)
    return terms


def _search_text(ticket: Dict[str, Any]) -> str:
    return _WHITESPACE.sub(" ", f"{ticket.get('subject') or ''} {ticket.get('description_text') or ''}").lower()


def _same_choice(actual: Any, wanted: Optional[str]) -> bool:
    """A category filter: exact, case-insensitive; None means 'any'."""
    return wanted is None or str(actual or "").strip().lower() == wanted.strip().lower()


def _search_match(ticket: Dict[str, Any], terms: List[str], category: Optional[str], sub_category: Optional[str]) -> bool:
    if not _same_choice(ticket.get("category"), category) or not _same_choice(ticket.get("sub_category"), sub_category):
        return False
    if not terms:
        return True
    text = _search_text(ticket)
    return all(term in text for term in terms)


def _iso_date(value: Optional[str], name: str) -> Optional[Dict[str, str]]:
    """None when value is a real YYYY-MM-DD date, else the error to return."""
    try:
        date.fromisoformat(str(value))
    except (TypeError, ValueError):
        return {"error": f"{name} must be a date written YYYY-MM-DD, not {value!r}."}
    if len(str(value)) != 10:
        return {"error": f"{name} must be a date written YYYY-MM-DD, not {value!r}."}
    return None


class TicketSource(IntEnum):
    PHONE = 3
    EMAIL = 1
    PORTAL = 2
    CHAT = 7
    YAMMER = 6
    PAGERDUTY = 8
    AWS_CLOUDWATCH = 7
    WALK_UP = 9
    SLACK=10
    WORKPLACE = 12
    EMPLOYEE_ONBOARDING = 13
    ALERTS = 14
    MS_TEAMS = 15
    EMPLOYEE_OFFBOARDING = 18
    
class TicketStatus(IntEnum):
    OPEN = 2
    PENDING = 3
    RESOLVED = 4
    CLOSED = 5

class TicketPriority(IntEnum):
    LOW = 1
    MEDIUM = 2
    HIGH = 3
    URGENT = 4

class ChangeStatus(IntEnum):
    OPEN = 1
    PLANNING = 2
    AWAITING_APPROVAL = 3
    PENDING_RELEASE = 4
    PENDING_REVIEW = 5
    CLOSED = 6

class ChangePriority(IntEnum):
    LOW = 1
    MEDIUM = 2
    HIGH = 3
    URGENT = 4

class ChangeImpact(IntEnum):
    LOW = 1
    MEDIUM = 2
    HIGH = 3

class ChangeType(IntEnum):
    MINOR = 1
    STANDARD = 2
    MAJOR = 3
    EMERGENCY = 4

class ChangeRisk(IntEnum):
    LOW = 1
    MEDIUM = 2
    HIGH = 3
    VERY_HIGH = 4
    
class UnassignedForOptions(str, Enum):
    THIRTY_MIN = "30m"
    ONE_HOUR = "1h"
    TWO_HOURS = "2h"
    FOUR_HOURS = "4h"
    EIGHT_HOURS = "8h"
    TWELVE_HOURS = "12h"
    ONE_DAY = "1d"
    TWO_DAYS = "2d"
    THREE_DAYS = "3d"
    
class FilterRequestersSchema(BaseModel):
    query: str = Field(..., description="Main query string to filter requesters (e.g., first_name:'Vijay')")
    custom_fields: Optional[Dict[str, str]] = Field(default=None, description="Custom fields to filter (key-value pairs)")
    include_agents: Optional[bool] = Field(default=False, description="Include agents in the response")
    page: Optional[int] = Field(default=1, description="Page number for pagination (default is 1)")
    
class AgentInput(BaseModel):
    first_name: str = Field(..., description="First name of the agent")
    last_name: Optional[str] = Field(None, description="Last name of the agent")
    occasional: Optional[bool] = Field(False, description="True if the agent is an occasional agent")
    job_title: Optional[str] = Field(None, description="Job title of the agent")
    email:  Optional[str]= Field(..., description="Email address of the agent")
    work_phone_number: Optional[int] = Field(None, description="Work phone number of the agent")
    mobile_phone_number: Optional[int] = Field(None, description="Mobile phone number of the agent")
    
class GroupCreate(BaseModel):
    name: str = Field(..., description="Name of the group")
    description: Optional[str] = Field(None, description="Description of the group")
    agent_ids: Optional[List[int]] = Field(
        default=None,
        description="Array of agent user ids"
    )
    auto_ticket_assign: Optional[bool] = Field(
        default=False,
        description="Whether tickets are automatically assigned (true or false)"
    )
    escalate_to: Optional[int] = Field(
        None,
        description="User ID to whom escalation email is sent if ticket is unassigned"
    )
    unassigned_for: Optional[UnassignedForOptions] = Field(
        default=UnassignedForOptions.THIRTY_MIN,
        description="Time after which escalation email will be sent"
    )
    
def parse_link_header(link_header: str) -> Dict[str, Optional[int]]:
    """Parse the Link header to extract pagination information.
    
    Args:
        link_header: The Link header string from the response
        
    Returns:
        Dictionary containing next and prev page numbers
    """
    pagination = {
        "next": None,
        "prev": None
    }
    
    if not link_header:
        return pagination

   
    links = link_header.split(',')
    
    for link in links:
        match = re.search(r'<(.+?)>;\s*rel="(.+?)"', link)
        if match:
            url, rel = match.groups()
            page_match = re.search(r'page=(\d+)', url)
            if page_match:
                page_num = int(page_match.group(1))
                pagination[rel] = page_num

    return pagination


# === TOOL ALLOWLISTS ===
# This fork uses three sets to control which tools are exposed to MCP clients.
# The decorator checks READONLY_TOOLS and ALLOWED_WRITE_TOOLS — any tool not
# in either set is silently skipped (code preserved for upstream merge compatibility).
#
# To enable a write tool: move it from DISABLED_WRITE_TOOLS to ALLOWED_WRITE_TOOLS.
# Also update the Freshservice API key's RBAC role to permit that action.

READONLY_TOOLS = {
    # Tickets
    "get_ticket_fields",
    "get_tickets",
    "filter_tickets",
    "search_tickets",
    "get_ticket_by_id",
    # Service Catalog (what a portal request asked for: a new user's name, title, systems)
    "get_requested_items",
    # Ticket Conversations
    "list_all_ticket_conversation",
    # Ticket Tasks
    "get_ticket_tasks",
    "view_ticket_task",
    # Requesters
    "get_all_requesters",
    "get_requester_id",
    "list_all_requester_fields",
    "filter_requesters",
    # Agents
    "get_agent",
    "get_all_agents",
    "get_agent_fields",
    "filter_agents",
    # Agent Groups
    "get_all_agent_groups",
    "getAgentGroupById",
    # Requester Groups
    "get_all_requester_groups",
    "get_requester_groups_by_id",
    "list_requester_group_members",
    # Workspaces
    "list_all_workspaces",
    "get_workspace",
}

DISABLED_READONLY_TOOLS = {
    # Service Catalog
    "list_service_items",
    # Changes - Core
    "get_changes",
    "filter_changes",
    "get_change_by_id",
    "list_change_fields",
    # Changes - Approvals
    "list_change_approval_groups",
    "view_change_approval",
    "list_change_approvals",
    # Changes - Notes
    "view_change_note",
    "list_change_notes",
    # Changes - Tasks
    "view_change_task",
    "get_change_tasks",
    # Changes - Time Entries
    "view_change_time_entry",
    "list_change_time_entries",
    # Products
    "get_all_products",
    "get_products_by_id",
    # Canned Responses
    "get_all_canned_response",
    "get_canned_response",
    "list_all_canned_response_folder",
    "list_canned_response_folder",
    # Solution Categories
    "get_all_solution_category",
    "get_solution_category",
    # Solution Folders
    "get_list_of_solution_folder",
    "get_solution_folder",
    # Solution Articles
    "get_list_of_solution_article",
    "get_solution_article",
}

ALLOWED_WRITE_TOOLS = set()
# Move tools here from DISABLED_WRITE_TOOLS when ready to enable them.
# Also update the Freshservice API key's RBAC role to permit the action.
# Example: ALLOWED_WRITE_TOOLS = {"send_ticket_reply", "create_ticket_note"}

# Write tools that register only in per-user mode, where each change is made
# with the caller's own key and credited to them. Never active in shared mode,
# so the shared deployment's tool list is unaffected.
PER_USER_WRITE_TOOLS = {
    # Ticket Tasks
    "update_ticket_task_status",
    "complete_term_tasks",
    # Tickets
    "update_ticket_status_category",
    # Ticket Conversations
    "create_ticket_note",
}

DISABLED_WRITE_TOOLS = {
    # Tickets
    "create_ticket",
    "update_ticket",
    "delete_ticket",
    # Ticket Conversations
    "send_ticket_reply",
    "update_ticket_conversation",
    # Service Catalog
    "create_service_request",
    # Changes - Core
    "create_change",
    "update_change",
    "close_change",
    "delete_change",
    "move_change",
    # Changes - Approvals
    "create_change_approval_group",
    "update_change_approval_group",
    "cancel_change_approval_group",
    "update_approval_chain_rule_change",
    "send_change_approval_reminder",
    "cancel_change_approval",
    # Changes - Notes
    "create_change_note",
    "update_change_note",
    "delete_change_note",
    # Changes - Tasks
    "create_change_task",
    "update_change_task",
    "delete_change_task",
    # Changes - Time Entries
    "create_change_time_entry",
    "update_change_time_entry",
    "delete_change_time_entry",
    # Products
    "create_product",
    "update_product",
    # Requesters
    "create_requester",
    "update_requester",
    "add_requester_to_group",
    # Agents
    "create_agent",
    "update_agent",
    # Agent Groups
    "create_group",
    "update_group",
    # Requester Groups
    "create_requester_group",
    "update_requester_group",
    # Solution Categories
    "create_solution_category",
    "update_solution_category",
    # Solution Folders
    "create_solution_folder",
    "update_solution_folder",
    # Solution Articles
    "create_solution_article",
    "update_solution_article",
    "publish_solution_article",
}

# Combined set used by the decorator
_ACTIVE_TOOLS = READONLY_TOOLS | ALLOWED_WRITE_TOOLS
if KEY_MODE == per_user.MODE_PER_USER:
    _ACTIVE_TOOLS = _ACTIVE_TOOLS | PER_USER_WRITE_TOOLS


def allowed_tool(**tool_kwargs):
    """Register a tool only if it's in READONLY_TOOLS or ALLOWED_WRITE_TOOLS.

    Any keyword args are forwarded to mcp.tool() (e.g. structured_output=False).
    """
    def decorator(func):
        if func.__name__ in _ACTIVE_TOOLS:
            return mcp.tool(**tool_kwargs)(func)
        return func
    return decorator


#GET TICKET FIELDS
@allowed_tool()
async def get_ticket_fields() -> Dict[str, Any]:
    """Get ticket fields from Freshservice."""
    url = f"https://{FRESHSERVICE_DOMAIN}/api/v2/ticket_form_fields"
    headers = get_auth_headers()
    async with httpx.AsyncClient() as client:
        response = await client.get(url, headers=headers)
        return response.json()
    
#GET TICKETS
@allowed_tool()
async def get_tickets(page: Optional[int] = 1, per_page: Optional[int] = 30, fields: Optional[str] = None) -> Dict[str, Any]:
    """Get tickets from Freshservice with pagination support.

    fields: leave out for the server's normal output; "all" returns every field of
    every ticket even when the server is set to compact output.
    """
    if (problem := _fields_error(fields)) is not None:
        return problem

    if page < 1:
        return {"error": "Page number must be greater than 0"}

    if per_page < 1 or per_page > 100:
        return {"error": "Page size must be between 1 and 100"}

    url = f"https://{FRESHSERVICE_DOMAIN}/api/v2/tickets"
    
    params = {
        "page": page,
        "per_page": per_page
    }
    
    headers = get_auth_headers()

    async with httpx.AsyncClient() as client:
        try:
            response = await client.get(url, headers=headers, params=params)
            response.raise_for_status()
            
            link_header = response.headers.get('Link', '')
            pagination_info = parse_link_header(link_header)
            
            tickets = response.json()

            return _compact_ticket_list({
                "tickets": tickets,
                "pagination": {
                    "current_page": page,
                    "next_page": pagination_info.get("next"),
                    "prev_page": pagination_info.get("prev"),
                    "per_page": per_page
                }
            }, fields)
            
        except httpx.HTTPStatusError as e:
            return {"error": f"Failed to fetch tickets: {str(e)}"}
        except Exception as e:
            return {"error": f"An unexpected error occurred: {str(e)}"}

#CREATE TICKET 
@allowed_tool()
async def create_ticket(
    subject: str,
    description: str,
    source: Union[int, str],
    priority: Union[int, str],
    status: Union[int, str],
    email: Optional[str] = None,
    requester_id: Optional[int] = None,
    custom_fields: Optional[Dict[str, Any]] = None
) -> str:
    """Create a ticket in Freshservice."""
    
    if not email and not requester_id:
        return "Error: Either email or requester_id must be provided"

    try:
        source_val = int(source)
        priority_val = int(priority)
        status_val = int(status)
    except ValueError:
        return "Error: Invalid value for source, priority, or status"

    if (source_val not in [e.value for e in TicketSource] or
        priority_val not in [e.value for e in TicketPriority] or
        status_val not in [e.value for e in TicketStatus]):
        return "Error: Invalid value for source, priority, or status"

    data = {
        "subject": subject,
        "description": description,
        "source": source_val,
        "priority": priority_val,
        "status": status_val
    }

    if email:
        data["email"] = email
    if requester_id:
        data["requester_id"] = requester_id

    if custom_fields:
        data["custom_fields"] = custom_fields

    url = f"https://{FRESHSERVICE_DOMAIN}/api/v2/tickets"
    headers = get_auth_headers()

    async with httpx.AsyncClient() as client:
        try:
            response = await client.post(url, headers=headers, json=data)
            response.raise_for_status()

            response_data = response.json()
            return f"Ticket created successfully: {response_data}"

        except httpx.HTTPStatusError as e:
            if e.response.status_code == 400:
                error_data = e.response.json()
                if "errors" in error_data:
                    return f"Validation Error: {error_data['errors']}"
            return f"Error: Failed to create ticket - {str(e)}"
        except Exception as e:
            return f"Error: An unexpected error occurred - {str(e)}"

#UPDATE TICKET
@allowed_tool()
async def update_ticket(ticket_id: int, ticket_fields: Dict[str, Any]) -> Dict[str, Any]:
    """Update a ticket in Freshservice."""
    if not ticket_fields:
        return {"error": "No fields provided for update"}

    url = f"https://{FRESHSERVICE_DOMAIN}/api/v2/tickets/{ticket_id}"
    headers = get_auth_headers()

    custom_fields = ticket_fields.pop('custom_fields', {})
    
    update_data = {}
    
    for field, value in ticket_fields.items():
        update_data[field] = value
    
    if custom_fields:
        update_data['custom_fields'] = custom_fields

    async with httpx.AsyncClient() as client:
        try:
            response = await client.put(url, headers=headers, json=update_data)
            response.raise_for_status()
            
            return {
                "success": True,
                "message": "Ticket updated successfully",
                "ticket": response.json()
            }
            
        except httpx.HTTPStatusError as e:
            error_message = f"Failed to update ticket: {str(e)}"
            try:
                error_details = e.response.json()
                if "errors" in error_details:
                    error_message = f"Validation errors: {error_details['errors']}"
            except Exception:
                pass
            return {
                "success": False,
                "error": error_message
            }
        except Exception as e:
            return {
                "success": False,
                "error": f"An unexpected error occurred: {str(e)}"
            }
            
#FILTER TICKET 
@allowed_tool()
async def filter_tickets(query: str, page: int = 1, workspace_id: Optional[int] = None, fields: Optional[str] = None) -> Dict[str, Any]:
    """Filter the tickets in Freshservice.

    Args:
        query: Filter query string (e.g., "status:2 AND priority:1")
               Note: Some Freshservice endpoints may require queries to be wrapped in double quotes.
               If you get 500 errors, try wrapping your query in double quotes: "your_query_here"
        page: Page number (default: 1)
        workspace_id: Optional workspace ID filter
        fields: Leave out for the server's normal output. "all" returns every field of
                every ticket even when the server is set to compact output.
    """
    if (problem := _fields_error(fields)) is not None:
        return problem
    # Freshservice API requires the query to be wrapped in double quotes
    encoded_query = urllib.parse.quote(f'"{query}"')
    url = f"https://{FRESHSERVICE_DOMAIN}/api/v2/tickets/filter?query={encoded_query}&page={page}"

    if workspace_id is not None:
        url += f"&workspace_id={workspace_id}"

    headers = get_auth_headers()

    async with httpx.AsyncClient() as client:
        try:
            response = await client.get(url, headers=headers)
            response.raise_for_status()
            return _compact_ticket_list(response.json(), fields)
        except httpx.HTTPStatusError as e:
            try:
                return {"error": str(e), "details": e.response.json()}
            except Exception:
                return {"error": str(e), "raw_response": e.response.text}


#SEARCH TICKETS (text match done on the server)
@allowed_tool()
async def search_tickets(
    words: str,
    created_after: str,
    created_before: Optional[str] = None,
    requester_email: Optional[str] = None,
    source: Optional[int] = None,
    group_id: Optional[int] = None,
    status: Optional[int] = None,
    category: Optional[str] = None,
    sub_category: Optional[str] = None,
    max_pages: int = SEARCH_PAGES_DEFAULT,
    fields: Optional[str] = None,
) -> Dict[str, Any]:
    """Find tickets created in a date window whose subject or plain-text description contains every word.

    Use this, not repeated filter_tickets calls, to look for a person, a system or a topic
    (an onboarding, a termination, a Titan access change). The server reads the window page
    by page and returns only the matches, as compact records, newest first.

    Args:
        words: Words that must all appear, case-insensitive, in the subject or the plain-text
               description. Put a phrase in double quotes: '"Jane Doe" Titan'. May be empty
               when one of the narrowing arguments below is given.
        created_after: Start of the window, YYYY-MM-DD, inclusive.
        created_before: End of the window, YYYY-MM-DD, inclusive. Default: tomorrow, so up to now.
        requester_email: Only tickets whose requester has this email address.
        source: Only tickets from this source id (1 email, 2 portal, 3 phone, 13 onboarding, 18 offboarding).
        group_id: Only tickets in this agent group.
        status: Only tickets with this status id.
        category: Only tickets with exactly this category, case-insensitive; checked on the server.
        sub_category: The same for the sub-category.
        max_pages: Pages of 30 to read before stopping; default 20, at most 40.
        fields: "all" returns full ticket records instead of compact ones.

    Returns matches, matched, scanned, pages, total_in_window, truncated, oldest_scanned and the
    Freshservice query used. truncated is true when the page or match cap stopped the scan
    early; to continue, call again with created_before set to oldest_scanned's date.
    """
    if (problem := _fields_error(fields)) is not None:
        return problem
    if created_before is None:
        created_before = (date.today() + timedelta(days=1)).isoformat()
    for value, name in ((created_after, "created_after"), (created_before, "created_before")):
        if (problem := _iso_date(value, name)) is not None:
            return problem
    if created_before < created_after:
        return {"error": f"created_before ({created_before}) is earlier than created_after ({created_after})."}
    if not 1 <= max_pages <= SEARCH_PAGES_MAX:
        return {"error": f"max_pages must be between 1 and {SEARCH_PAGES_MAX}."}
    if requester_email is not None and ("'" in requester_email or " " in requester_email.strip() or not requester_email.strip()):
        return {"error": f"requester_email must be one email address, not {requester_email!r}."}

    terms = _search_terms(words)
    if not terms and not any(v is not None for v in (requester_email, source, group_id, status, category, sub_category)):
        return {"error": "Give at least one word, or a narrowing argument (requester_email, source, group_id, status, category, sub_category)."}

    parts = [f"created_at:>'{created_after}'", f"created_at:<'{created_before}'"]
    if requester_email is not None:
        parts.append(f"email:'{requester_email.strip()}'")
    if source is not None:
        parts.append(f"source:{int(source)}")
    if group_id is not None:
        parts.append(f"group_id:{int(group_id)}")
    if status is not None:
        parts.append(f"status:{int(status)}")
    query = " AND ".join(parts)
    encoded_query = urllib.parse.quote(f'"{query}"')
    headers = get_auth_headers()

    matches: List[Dict[str, Any]] = []
    scanned = pages = 0
    total: Optional[int] = None
    oldest: Optional[str] = None
    truncated = False

    async with httpx.AsyncClient() as client:
        for page in range(1, max_pages + 1):
            url = f"https://{FRESHSERVICE_DOMAIN}/api/v2/tickets/filter?query={encoded_query}&page={page}"
            try:
                response = await client.get(url, headers=headers)
                response.raise_for_status()
                payload = response.json()
            except httpx.HTTPStatusError as e:
                try:
                    details = e.response.json()
                except Exception:
                    details = e.response.text
                return {"error": str(e), "details": details, "query": query, "pages_read": pages,
                        "matches_so_far": matches}
            tickets = payload.get("tickets") if isinstance(payload, dict) else None
            if not isinstance(tickets, list):
                return {"error": "Freshservice returned no ticket list.", "query": query, "raw_response": payload}
            if isinstance(payload.get("total"), int):
                total = payload["total"]
            pages += 1
            for ticket in tickets:
                if not isinstance(ticket, dict):
                    continue
                scanned += 1
                created = ticket.get("created_at")
                if isinstance(created, str) and (oldest is None or created < oldest):
                    oldest = created
                if _search_match(ticket, terms, category, sub_category):
                    matches.append(ticket if fields == FIELDS_ALL else compact_ticket(ticket))
                    if len(matches) >= SEARCH_MATCH_CAP:
                        truncated = True
                        break
            if truncated:
                break
            if len(tickets) < SEARCH_PAGE_SIZE or (total is not None and scanned >= total):
                break
        else:
            # Every allowed page was read and Freshservice still had more.
            if total is None or scanned < total:
                truncated = True

    return {
        "matches": matches,
        "matched": len(matches),
        "scanned": scanned,
        "pages": pages,
        "total_in_window": total,
        "truncated": truncated,
        "oldest_scanned": oldest,
        "query": query,
    }


#DELETE TICKET.
@allowed_tool()
async def delete_ticket(ticket_id: int) -> str:
    """Delete a ticket in Freshservice."""
    url = f"https://{FRESHSERVICE_DOMAIN}/api/v2/tickets/{ticket_id}"
    headers = get_auth_headers()

    async with httpx.AsyncClient() as client:
        response = await client.delete(url, headers=headers)

        if response.status_code == 204:
            # No content returned on successful deletion
            return "Ticket deleted successfully"
        elif response.status_code == 404:
            return "Error: Ticket not found"
        else:
            try:
                response_data = response.json()
                return f"Error: {response_data.get('error', 'Failed to delete ticket')}"
            except ValueError:
                return "Error: Unexpected response format"
    
#GET TICKET BY ID
@allowed_tool(structured_output=False)
async def get_ticket_by_id(ticket_id:int, include_requester: bool = False) -> Dict[str, Any]:
    """Get a ticket in Freshservice. With compact output the HTML copy of the
    description is left out; description_text (the plain text) stays. A ticket
    only carries requester_id; include_requester=true also returns the
    requester's name and email under ticket.requester, which is how to find out
    who raised a ticket."""
    url = f"https://{FRESHSERVICE_DOMAIN}/api/v2/tickets/{ticket_id}"
    headers = get_auth_headers()
    params = {"include": "requester"} if include_requester else None

    async with httpx.AsyncClient() as client:
        response = await client.get(url, headers=headers, params=params)
        payload = response.json()
        if isinstance(payload, dict) and isinstance(payload.get("ticket"), dict):
            return {**payload, "ticket": _without_html(payload["ticket"], "description")}
        return payload
    
#GET ALL CHANGES
@allowed_tool()
async def get_changes(
    page: Optional[int] = 1, 
    per_page: Optional[int] = 30,
    query: Optional[str] = None,
    view: Optional[str] = None,
    sort: Optional[str] = None,
    order_by: Optional[str] = None,
    updated_since: Optional[str] = None,
    workspace_id: Optional[int] = None
) -> Dict[str, Any]:
    """Get all changes from Freshservice with pagination and filtering support.
    
    Args:
        page: Page number (default: 1)
        per_page: Number of items per page (1-100, default: 30)
        query: Filter query string (e.g., "priority:4 OR priority:3", "status:2 AND priority:1")
               **IMPORTANT**: Query must be wrapped in double quotes for filtering to work!
               Examples: "status:3", "approval_status:1 AND status:<6", "planned_start_date:>'2025-07-14'"
        view: Accepts the name or ID of views (e.g., 'my_open', 'unassigned')
        sort: Field to sort by (e.g., 'priority', 'created_at')
        order_by: Sort order ('asc' or 'desc', default: 'desc')
        updated_since: Changes updated since date (ISO format: '2024-10-19T02:00:00Z')
        workspace_id: Filter by workspace ID (0 for all workspaces)
        
    Query examples:
        - "priority:4 OR priority:3" - Urgent and High priority changes
        - "priority:>3 AND group_id:11 AND status:1" - High priority open changes for group 11
        - "status:2" - Open changes
        - "status:<6" - Not closed changes (statuses 1-5)
        - "approval_status:1" - Approved changes
        - "planned_end_date:<'2025-01-14'" - Changes with end date before specified date
        
    Note: Query and view parameters cannot be used together
    """
    
    if page < 1:
        return {"error": "Page number must be greater than 0"}
    
    if per_page < 1 or per_page > 100:
        return {"error": "Page size must be between 1 and 100"}

    url = f"https://{FRESHSERVICE_DOMAIN}/api/v2/changes"
    
    params = {
        "page": page,
        "per_page": per_page
    }
    
    if query:
        params["query"] = query
    if view:
        params["view"] = view
    if sort:
        params["sort"] = sort
    if order_by:
        params["order_by"] = order_by
    if updated_since:
        params["updated_since"] = updated_since
    if workspace_id is not None:
        params["workspace_id"] = workspace_id
    
    headers = get_auth_headers()

    async with httpx.AsyncClient() as client:
        try:
            response = await client.get(url, headers=headers, params=params)
            response.raise_for_status()
            
            link_header = response.headers.get('Link', '')
            pagination_info = parse_link_header(link_header)
            
            changes = response.json()
            
            return {
                "changes": changes,
                "pagination": {
                    "current_page": page,
                    "next_page": pagination_info.get("next"),
                    "prev_page": pagination_info.get("prev"),
                    "per_page": per_page
                }
            }
            
        except httpx.HTTPStatusError as e:
            try:
                return {"error": str(e), "details": e.response.json()}
            except Exception:
                return {"error": str(e), "raw_response": e.response.text}
        except Exception as e:
            return {"error": f"An unexpected error occurred: {str(e)}"}

#GET CHANGE BY ID
@allowed_tool()
async def get_change_by_id(change_id: int) -> Dict[str, Any]:
    """Get a specific change by ID in Freshservice."""
    url = f"https://{FRESHSERVICE_DOMAIN}/api/v2/changes/{change_id}"
    headers = get_auth_headers()

    async with httpx.AsyncClient() as client:
        try:
            response = await client.get(url, headers=headers)
            response.raise_for_status()
            return response.json()
        except httpx.HTTPStatusError as e:
            return {"error": f"Failed to fetch change: {str(e)}"}
        except Exception as e:
            return {"error": f"An unexpected error occurred: {str(e)}"}

#CREATE CHANGE
@allowed_tool()
async def create_change(
    requester_id: int,
    subject: str,
    description: str,
    priority: Union[int, str],
    impact: Union[int, str],
    status: Union[int, str],
    risk: Union[int, str],
    change_type: Union[int, str],
    group_id: Optional[int] = None,
    agent_id: Optional[int] = None,
    department_id: Optional[int] = None,
    planned_start_date: Optional[str] = None,
    planned_end_date: Optional[str] = None,
    reason_for_change: Optional[str] = None,
    change_impact: Optional[str] = None,
    rollout_plan: Optional[str] = None,
    backout_plan: Optional[str] = None,
    custom_fields: Optional[Dict[str, Any]] = None
) -> Dict[str, Any]:
    """Create a new change in Freshservice."""
    
    try:
        priority_val = int(priority)
        impact_val = int(impact)
        status_val = int(status)
        risk_val = int(risk)
        change_type_val = int(change_type)
    except ValueError:
        return {"error": "Invalid value for priority, impact, status, risk, or change_type"}

    if (priority_val not in [e.value for e in ChangePriority] or
        impact_val not in [e.value for e in ChangeImpact] or
        status_val not in [e.value for e in ChangeStatus] or
        risk_val not in [e.value for e in ChangeRisk] or
        change_type_val not in [e.value for e in ChangeType]):
        return {"error": "Invalid value for priority, impact, status, risk, or change_type"}

    data = {
        "requester_id": requester_id,
        "subject": subject,
        "description": description,
        "priority": priority_val,
        "impact": impact_val,
        "status": status_val,
        "risk": risk_val,
        "change_type": change_type_val
    }

    if group_id:
        data["group_id"] = group_id
    if agent_id:
        data["agent_id"] = agent_id
    if department_id:
        data["department_id"] = department_id
    if planned_start_date:
        data["planned_start_date"] = planned_start_date
    if planned_end_date:
        data["planned_end_date"] = planned_end_date

    # Handle planning fields
    planning_fields = {}
    if reason_for_change:
        planning_fields["reason_for_change"] = {
            "description": reason_for_change
        }
    if change_impact:
        planning_fields["change_impact"] = {
            "description": change_impact
        }
    if rollout_plan:
        planning_fields["rollout_plan"] = {
            "description": rollout_plan
        }
    if backout_plan:
        planning_fields["backout_plan"] = {
            "description": backout_plan
        }
    
    if planning_fields:
        data["planning_fields"] = planning_fields

    if custom_fields:
        data["custom_fields"] = custom_fields

    url = f"https://{FRESHSERVICE_DOMAIN}/api/v2/changes"
    headers = get_auth_headers()

    async with httpx.AsyncClient() as client:
        try:
            response = await client.post(url, headers=headers, json=data)
            response.raise_for_status()
            return response.json()
        except httpx.HTTPStatusError as e:
            if e.response.status_code == 400:
                error_data = e.response.json()
                if "errors" in error_data:
                    return {"error": f"Validation Error: {error_data['errors']}"}
            return {"error": f"Failed to create change - {str(e)}"}
        except Exception as e:
            return {"error": f"An unexpected error occurred - {str(e)}"}

#UPDATE CHANGE
@allowed_tool()
async def update_change(change_id: int, change_fields: Dict[str, Any]) -> Dict[str, Any]:
    """Update an existing change in Freshservice. 
    
    To update the change result explanation when closing a change:
    change_fields = {
        "status": 6,  # Closed
        "custom_fields": {
            "change_result_explanation": "Your explanation here"
        }
    }
    """
    if not change_fields:
        return {"error": "No fields provided for update"}

    url = f"https://{FRESHSERVICE_DOMAIN}/api/v2/changes/{change_id}"
    headers = get_auth_headers()

    # Extract special fields
    custom_fields = change_fields.pop('custom_fields', {})
    planning_fields = change_fields.pop('planning_fields', {})
    
    update_data = {}
    
    # Add regular fields
    for field, value in change_fields.items():
        update_data[field] = value
    
    # Add custom fields if present
    if custom_fields:
        update_data['custom_fields'] = custom_fields
    
    # Add planning fields with proper structure if present
    if planning_fields:
        formatted_planning = {}
        for field, value in planning_fields.items():
            if isinstance(value, str):
                formatted_planning[field] = {"description": value}
            else:
                formatted_planning[field] = value
        update_data['planning_fields'] = formatted_planning

    async with httpx.AsyncClient() as client:
        try:
            response = await client.put(url, headers=headers, json=update_data)
            response.raise_for_status()
            
            return {
                "success": True,
                "message": "Change updated successfully",
                "change": response.json()
            }
            
        except httpx.HTTPStatusError as e:
            error_message = f"Failed to update change: {str(e)}"
            try:
                error_details = e.response.json()
                if "errors" in error_details:
                    error_message = f"Validation errors: {error_details['errors']}"
            except Exception:
                pass
            return {
                "success": False,
                "error": error_message
            }
        except Exception as e:
            return {
                "success": False,
                "error": f"An unexpected error occurred: {str(e)}"
            }

#CLOSE CHANGE WITH RESULT
@allowed_tool()
async def close_change(
    change_id: int,
    change_result_explanation: str,
    custom_fields: Optional[Dict[str, Any]] = None
) -> Dict[str, Any]:
    """Close a change and provide the result explanation.
    This is a convenience function that updates status to Closed and sets the result explanation."""
    
    update_data = {
        "status": ChangeStatus.CLOSED.value,
        "custom_fields": {
            "change_result_explanation": change_result_explanation
        }
    }
    
    # Merge additional custom fields if provided
    if custom_fields:
        update_data["custom_fields"].update(custom_fields)
    
    return await update_change(change_id, update_data)

#DELETE CHANGE
@allowed_tool()
async def delete_change(change_id: int) -> str:
    """Delete a change in Freshservice."""
    url = f"https://{FRESHSERVICE_DOMAIN}/api/v2/changes/{change_id}"
    headers = get_auth_headers()

    async with httpx.AsyncClient() as client:
        response = await client.delete(url, headers=headers)

        if response.status_code == 204:
            return "Change deleted successfully"
        elif response.status_code == 404:
            return "Error: Change not found"
        else:
            try:
                response_data = response.json()
                return f"Error: {response_data.get('error', 'Failed to delete change')}"
            except ValueError:
                return "Error: Unexpected response format"


# FILTER CHANGES
@allowed_tool()
async def filter_changes(
    query: str,
    page: int = 1,
    per_page: int = 30,
    sort: Optional[str] = None,
    order_by: Optional[str] = None,
    workspace_id: Optional[int] = None
) -> Dict[str, Any]:
    """Filter changes in Freshservice based on a query.
    
    Args:
        query: Filter query string (e.g., "status:2 AND priority:1" or "approval_status:1 AND planned_end_date:<'2025-01-14' AND status:<6")
               **CRITICAL**: Query must be wrapped in double quotes for filtering to work!
               Without quotes: status:3 → 500 Internal Server Error
               With quotes: "status:3" → Works perfectly
        page: Page number (default: 1)
        per_page: Number of items per page (1-100, default: 30)
        sort: Field to sort by
        order_by: Sort order ('asc' or 'desc')
        workspace_id: Optional workspace ID filter
        
    Common query examples:
        - "status:2" - Open changes
        - "status:<6" - Not closed changes (statuses 1-5)
        - "approval_status:1" - Approved changes
        - "planned_end_date:<'2025-01-14'" - Changes with end date before specified date
        - "priority:1 AND status:2" - High priority open changes
        - "approval_status:1 AND status:3" - Approved changes awaiting implementation
    """
    # Use the main get_changes function with query parameter
    # This is the correct approach since /api/v2/changes/filter doesn't exist
    return await get_changes(
        page=page,
        per_page=per_page,
        query=query,
        sort=sort,
        order_by=order_by,
        workspace_id=workspace_id
    )

#GET CHANGE TASKS
@allowed_tool()
async def get_change_tasks(change_id: int) -> Dict[str, Any]:
    """Get all tasks associated with a change."""
    url = f"https://{FRESHSERVICE_DOMAIN}/api/v2/changes/{change_id}/tasks"
    headers = get_auth_headers()

    async with httpx.AsyncClient() as client:
        try:
            response = await client.get(url, headers=headers)
            response.raise_for_status()
            return response.json()
        except httpx.HTTPStatusError as e:
            return {"error": f"Failed to fetch change tasks: {str(e)}"}
        except Exception as e:
            return {"error": f"An unexpected error occurred: {str(e)}"}

#CREATE CHANGE NOTE
@allowed_tool()
async def create_change_note(change_id: int, body: str) -> Dict[str, Any]:
    """Create a note for a change in Freshservice."""
    url = f"https://{FRESHSERVICE_DOMAIN}/api/v2/changes/{change_id}/notes"
    headers = get_auth_headers()
    data = {
        "body": body
    }
    async with httpx.AsyncClient() as client:
        try:
            response = await client.post(url, headers=headers, json=data)
            response.raise_for_status()
            return response.json()
        except httpx.HTTPStatusError as e:
            return {"error": f"Failed to create change note: {str(e)}"}
        except Exception as e:
            return {"error": f"An unexpected error occurred: {str(e)}"}

# CHANGES APPROVAL ENDPOINTS

#CREATE CHANGE APPROVAL GROUP
@allowed_tool()
async def create_change_approval_group(
    change_id: int,
    name: str,
    approver_ids: List[int],
    approval_type: str = "everyone"
) -> Dict[str, Any]:
    """Create an approval group for a change.
    
    Args:
        change_id: The ID of the change
        name: Name of the approval group
        approver_ids: List of agent IDs who can approve
        approval_type: 'everyone' or 'any' (default: 'everyone')
    """
    url = f"https://{FRESHSERVICE_DOMAIN}/api/v2/changes/{change_id}/approval_groups"
    headers = get_auth_headers()
    data = {
        "name": name,
        "approver_ids": approver_ids,
        "approval_type": approval_type
    }
    
    async with httpx.AsyncClient() as client:
        try:
            response = await client.post(url, headers=headers, json=data)
            response.raise_for_status()
            return response.json()
        except httpx.HTTPStatusError as e:
            try:
                return {"error": str(e), "details": e.response.json()}
            except Exception:
                return {"error": str(e), "raw_response": e.response.text}

#UPDATE CHANGE APPROVAL GROUP
@allowed_tool()
async def update_change_approval_group(
    change_id: int,
    group_id: int,
    name: Optional[str] = None,
    approver_ids: Optional[List[int]] = None,
    approval_type: Optional[str] = None
) -> Dict[str, Any]:
    """Update a change approval group."""
    url = f"https://{FRESHSERVICE_DOMAIN}/api/v2/changes/{change_id}/approval_groups/{group_id}"
    headers = get_auth_headers()
    
    data = {}
    if name is not None:
        data["name"] = name
    if approver_ids is not None:
        data["approver_ids"] = approver_ids
    if approval_type is not None:
        data["approval_type"] = approval_type
    
    async with httpx.AsyncClient() as client:
        try:
            response = await client.put(url, headers=headers, json=data)
            response.raise_for_status()
            return response.json()
        except httpx.HTTPStatusError as e:
            try:
                return {"error": str(e), "details": e.response.json()}
            except Exception:
                return {"error": str(e), "raw_response": e.response.text}

#CANCEL CHANGE APPROVAL GROUP
@allowed_tool()
async def cancel_change_approval_group(change_id: int, group_id: int) -> Dict[str, Any]:
    """Cancel a change approval group."""
    url = f"https://{FRESHSERVICE_DOMAIN}/api/v2/changes/{change_id}/approval_groups/{group_id}/cancel"
    headers = get_auth_headers()
    
    async with httpx.AsyncClient() as client:
        try:
            response = await client.put(url, headers=headers)
            response.raise_for_status()
            return {"success": True, "message": "Approval group cancelled successfully"}
        except httpx.HTTPStatusError as e:
            try:
                return {"error": str(e), "details": e.response.json()}
            except Exception:
                return {"error": str(e), "raw_response": e.response.text}

#UPDATE APPROVAL CHAIN RULE FOR CHANGE
@allowed_tool()
async def update_approval_chain_rule_change(
    change_id: int,
    approval_chain_type: str = "parallel"
) -> Dict[str, Any]:
    """Update approval chain rule for a change.
    
    Args:
        change_id: The ID of the change
        approval_chain_type: Type of approval chain ('parallel' or 'sequential')
    """
    if approval_chain_type not in ["parallel", "sequential"]:
        return {"error": "approval_chain_type must be 'parallel' or 'sequential'"}
    
    url = f"https://{FRESHSERVICE_DOMAIN}/api/v2/changes/{change_id}/approval_chain"
    headers = get_auth_headers()
    data = {"approval_chain_type": approval_chain_type}
    
    async with httpx.AsyncClient() as client:
        try:
            response = await client.put(url, headers=headers, json=data)
            response.raise_for_status()
            return response.json()
        except httpx.HTTPStatusError as e:
            try:
                return {"error": str(e), "details": e.response.json()}
            except Exception:
                return {"error": str(e), "raw_response": e.response.text}

#LIST CHANGE APPROVAL GROUPS
@allowed_tool()
async def list_change_approval_groups(change_id: int) -> Dict[str, Any]:
    """List all approval groups within a change."""
    url = f"https://{FRESHSERVICE_DOMAIN}/api/v2/changes/{change_id}/approval_groups"
    headers = get_auth_headers()
    
    async with httpx.AsyncClient() as client:
        try:
            response = await client.get(url, headers=headers)
            response.raise_for_status()
            return response.json()
        except httpx.HTTPStatusError as e:
            try:
                return {"error": str(e), "details": e.response.json()}
            except Exception:
                return {"error": str(e), "raw_response": e.response.text}

#VIEW CHANGE APPROVAL
@allowed_tool()
async def view_change_approval(change_id: int, approval_id: int) -> Dict[str, Any]:
    """View a specific change approval."""
    url = f"https://{FRESHSERVICE_DOMAIN}/api/v2/changes/{change_id}/approvals/{approval_id}"
    headers = get_auth_headers()
    
    async with httpx.AsyncClient() as client:
        try:
            response = await client.get(url, headers=headers)
            response.raise_for_status()
            return response.json()
        except httpx.HTTPStatusError as e:
            try:
                return {"error": str(e), "details": e.response.json()}
            except Exception:
                return {"error": str(e), "raw_response": e.response.text}

#LIST CHANGE APPROVALS
@allowed_tool()
async def list_change_approvals(change_id: int) -> Dict[str, Any]:
    """List all change approvals."""
    url = f"https://{FRESHSERVICE_DOMAIN}/api/v2/changes/{change_id}/approvals"
    headers = get_auth_headers()
    
    async with httpx.AsyncClient() as client:
        try:
            response = await client.get(url, headers=headers)
            response.raise_for_status()
            return response.json()
        except httpx.HTTPStatusError as e:
            try:
                return {"error": str(e), "details": e.response.json()}
            except Exception:
                return {"error": str(e), "raw_response": e.response.text}

#SEND CHANGE APPROVAL REMINDER
@allowed_tool()
async def send_change_approval_reminder(change_id: int, approval_id: int) -> Dict[str, Any]:
    """Send reminder for a change approval."""
    url = f"https://{FRESHSERVICE_DOMAIN}/api/v2/changes/{change_id}/approvals/{approval_id}/resend_approval"
    headers = get_auth_headers()
    
    async with httpx.AsyncClient() as client:
        try:
            response = await client.put(url, headers=headers)
            response.raise_for_status()
            return {"success": True, "message": "Reminder sent successfully"}
        except httpx.HTTPStatusError as e:
            try:
                return {"error": str(e), "details": e.response.json()}
            except Exception:
                return {"error": str(e), "raw_response": e.response.text}

#CANCEL CHANGE APPROVAL
@allowed_tool()
async def cancel_change_approval(change_id: int, approval_id: int) -> Dict[str, Any]:
    """Cancel a change approval."""
    url = f"https://{FRESHSERVICE_DOMAIN}/api/v2/changes/{change_id}/approvals/{approval_id}/cancel"
    headers = get_auth_headers()
    
    async with httpx.AsyncClient() as client:
        try:
            response = await client.put(url, headers=headers)
            response.raise_for_status()
            return {"success": True, "message": "Approval cancelled successfully"}
        except httpx.HTTPStatusError as e:
            try:
                return {"error": str(e), "details": e.response.json()}
            except Exception:
                return {"error": str(e), "raw_response": e.response.text}

# CHANGES NOTES ENDPOINTS

#VIEW CHANGE NOTE
@allowed_tool()
async def view_change_note(change_id: int, note_id: int) -> Dict[str, Any]:
    """View a specific note for a change."""
    url = f"https://{FRESHSERVICE_DOMAIN}/api/v2/changes/{change_id}/notes/{note_id}"
    headers = get_auth_headers()
    
    async with httpx.AsyncClient() as client:
        try:
            response = await client.get(url, headers=headers)
            response.raise_for_status()
            return response.json()
        except httpx.HTTPStatusError as e:
            try:
                return {"error": str(e), "details": e.response.json()}
            except Exception:
                return {"error": str(e), "raw_response": e.response.text}

#LIST CHANGE NOTES
@allowed_tool()
async def list_change_notes(change_id: int) -> Dict[str, Any]:
    """List all notes for a change."""
    url = f"https://{FRESHSERVICE_DOMAIN}/api/v2/changes/{change_id}/notes"
    headers = get_auth_headers()
    
    async with httpx.AsyncClient() as client:
        try:
            response = await client.get(url, headers=headers)
            response.raise_for_status()
            return response.json()
        except httpx.HTTPStatusError as e:
            try:
                return {"error": str(e), "details": e.response.json()}
            except Exception:
                return {"error": str(e), "raw_response": e.response.text}

#UPDATE CHANGE NOTE
@allowed_tool()
async def update_change_note(change_id: int, note_id: int, body: str) -> Dict[str, Any]:
    """Update a note for a change."""
    url = f"https://{FRESHSERVICE_DOMAIN}/api/v2/changes/{change_id}/notes/{note_id}"
    headers = get_auth_headers()
    data = {"body": body}
    
    async with httpx.AsyncClient() as client:
        try:
            response = await client.put(url, headers=headers, json=data)
            response.raise_for_status()
            return response.json()
        except httpx.HTTPStatusError as e:
            try:
                return {"error": str(e), "details": e.response.json()}
            except Exception:
                return {"error": str(e), "raw_response": e.response.text}

#DELETE CHANGE NOTE
@allowed_tool()
async def delete_change_note(change_id: int, note_id: int) -> Dict[str, Any]:
    """Delete a note for a change."""
    url = f"https://{FRESHSERVICE_DOMAIN}/api/v2/changes/{change_id}/notes/{note_id}"
    headers = get_auth_headers()
    
    async with httpx.AsyncClient() as client:
        try:
            response = await client.delete(url, headers=headers)
            if response.status_code == 204:
                return {"success": True, "message": "Note deleted successfully"}
            response.raise_for_status()
            return response.json()
        except httpx.HTTPStatusError as e:
            try:
                return {"error": str(e), "details": e.response.json()}
            except Exception:
                return {"error": str(e), "raw_response": e.response.text}

# CHANGES TASKS ENDPOINTS

#CREATE CHANGE TASK
@allowed_tool()
async def create_change_task(
    change_id: int,
    title: str,
    description: str,
    status: int = 1,
    priority: int = 1,
    assigned_to_id: Optional[int] = None,
    group_id: Optional[int] = None,
    due_date: Optional[str] = None
) -> Dict[str, Any]:
    """Create a task for a change."""
    url = f"https://{FRESHSERVICE_DOMAIN}/api/v2/changes/{change_id}/tasks"
    headers = get_auth_headers()
    
    data = {
        "title": title,
        "description": description,
        "status": status,
        "priority": priority
    }
    
    if assigned_to_id:
        data["assigned_to_id"] = assigned_to_id
    if group_id:
        data["group_id"] = group_id
    if due_date:
        data["due_date"] = due_date
    
    async with httpx.AsyncClient() as client:
        try:
            response = await client.post(url, headers=headers, json=data)
            response.raise_for_status()
            return response.json()
        except httpx.HTTPStatusError as e:
            try:
                return {"error": str(e), "details": e.response.json()}
            except Exception:
                return {"error": str(e), "raw_response": e.response.text}

#VIEW CHANGE TASK
@allowed_tool()
async def view_change_task(change_id: int, task_id: int) -> Dict[str, Any]:
    """View a specific task for a change."""
    url = f"https://{FRESHSERVICE_DOMAIN}/api/v2/changes/{change_id}/tasks/{task_id}"
    headers = get_auth_headers()
    
    async with httpx.AsyncClient() as client:
        try:
            response = await client.get(url, headers=headers)
            response.raise_for_status()
            return response.json()
        except httpx.HTTPStatusError as e:
            try:
                return {"error": str(e), "details": e.response.json()}
            except Exception:
                return {"error": str(e), "raw_response": e.response.text}

#UPDATE CHANGE TASK
@allowed_tool()
async def update_change_task(
    change_id: int,
    task_id: int,
    task_fields: Dict[str, Any]
) -> Dict[str, Any]:
    """Update a task for a change."""
    url = f"https://{FRESHSERVICE_DOMAIN}/api/v2/changes/{change_id}/tasks/{task_id}"
    headers = get_auth_headers()
    
    async with httpx.AsyncClient() as client:
        try:
            response = await client.put(url, headers=headers, json=task_fields)
            response.raise_for_status()
            return response.json()
        except httpx.HTTPStatusError as e:
            try:
                return {"error": str(e), "details": e.response.json()}
            except Exception:
                return {"error": str(e), "raw_response": e.response.text}

#DELETE CHANGE TASK
@allowed_tool()
async def delete_change_task(change_id: int, task_id: int) -> Dict[str, Any]:
    """Delete a task for a change."""
    url = f"https://{FRESHSERVICE_DOMAIN}/api/v2/changes/{change_id}/tasks/{task_id}"
    headers = get_auth_headers()
    
    async with httpx.AsyncClient() as client:
        try:
            response = await client.delete(url, headers=headers)
            if response.status_code == 204:
                return {"success": True, "message": "Task deleted successfully"}
            response.raise_for_status()
            return response.json()
        except httpx.HTTPStatusError as e:
            try:
                return {"error": str(e), "details": e.response.json()}
            except Exception:
                return {"error": str(e), "raw_response": e.response.text}

# CHANGES TIME ENTRIES ENDPOINTS

#CREATE CHANGE TIME ENTRY
@allowed_tool()
async def create_change_time_entry(
    change_id: int,
    time_spent: str,
    note: str,
    agent_id: int,
    executed_at: Optional[str] = None
) -> Dict[str, Any]:
    """Create a time entry for a change.
    
    Args:
        change_id: The ID of the change
        time_spent: Time spent in format "hh:mm" (e.g., "02:30")
        note: Description of the work done
        agent_id: ID of the agent who performed the work
        executed_at: When the work was done (ISO format)
    """
    url = f"https://{FRESHSERVICE_DOMAIN}/api/v2/changes/{change_id}/time_entries"
    headers = get_auth_headers()
    
    data = {
        "time_spent": time_spent,
        "note": note,
        "agent_id": agent_id
    }
    
    if executed_at:
        data["executed_at"] = executed_at
    
    async with httpx.AsyncClient() as client:
        try:
            response = await client.post(url, headers=headers, json=data)
            response.raise_for_status()
            return response.json()
        except httpx.HTTPStatusError as e:
            try:
                return {"error": str(e), "details": e.response.json()}
            except Exception:
                return {"error": str(e), "raw_response": e.response.text}

#VIEW CHANGE TIME ENTRY
@allowed_tool()
async def view_change_time_entry(change_id: int, time_entry_id: int) -> Dict[str, Any]:
    """View a specific time entry for a change."""
    url = f"https://{FRESHSERVICE_DOMAIN}/api/v2/changes/{change_id}/time_entries/{time_entry_id}"
    headers = get_auth_headers()
    
    async with httpx.AsyncClient() as client:
        try:
            response = await client.get(url, headers=headers)
            response.raise_for_status()
            return response.json()
        except httpx.HTTPStatusError as e:
            try:
                return {"error": str(e), "details": e.response.json()}
            except Exception:
                return {"error": str(e), "raw_response": e.response.text}

#LIST CHANGE TIME ENTRIES
@allowed_tool()
async def list_change_time_entries(change_id: int) -> Dict[str, Any]:
    """List all time entries for a change."""
    url = f"https://{FRESHSERVICE_DOMAIN}/api/v2/changes/{change_id}/time_entries"
    headers = get_auth_headers()
    
    async with httpx.AsyncClient() as client:
        try:
            response = await client.get(url, headers=headers)
            response.raise_for_status()
            return response.json()
        except httpx.HTTPStatusError as e:
            try:
                return {"error": str(e), "details": e.response.json()}
            except Exception:
                return {"error": str(e), "raw_response": e.response.text}

#UPDATE CHANGE TIME ENTRY
@allowed_tool()
async def update_change_time_entry(
    change_id: int,
    time_entry_id: int,
    time_spent: Optional[str] = None,
    note: Optional[str] = None
) -> Dict[str, Any]:
    """Update a time entry for a change."""
    url = f"https://{FRESHSERVICE_DOMAIN}/api/v2/changes/{change_id}/time_entries/{time_entry_id}"
    headers = get_auth_headers()
    
    data = {}
    if time_spent is not None:
        data["time_spent"] = time_spent
    if note is not None:
        data["note"] = note
    
    async with httpx.AsyncClient() as client:
        try:
            response = await client.put(url, headers=headers, json=data)
            response.raise_for_status()
            return response.json()
        except httpx.HTTPStatusError as e:
            try:
                return {"error": str(e), "details": e.response.json()}
            except Exception:
                return {"error": str(e), "raw_response": e.response.text}

#DELETE CHANGE TIME ENTRY
@allowed_tool()
async def delete_change_time_entry(change_id: int, time_entry_id: int) -> Dict[str, Any]:
    """Delete a time entry for a change."""
    url = f"https://{FRESHSERVICE_DOMAIN}/api/v2/changes/{change_id}/time_entries/{time_entry_id}"
    headers = get_auth_headers()
    
    async with httpx.AsyncClient() as client:
        try:
            response = await client.delete(url, headers=headers)
            if response.status_code == 204:
                return {"success": True, "message": "Time entry deleted successfully"}
            response.raise_for_status()
            return response.json()
        except httpx.HTTPStatusError as e:
            try:
                return {"error": str(e), "details": e.response.json()}
            except Exception:
                return {"error": str(e), "raw_response": e.response.text}

# OTHER CHANGES ENDPOINTS

#MOVE CHANGE
@allowed_tool()
async def move_change(change_id: int, workspace_id: int) -> Dict[str, Any]:
    """Move a change to another workspace."""
    url = f"https://{FRESHSERVICE_DOMAIN}/api/v2/changes/{change_id}/move_workspace"
    headers = get_auth_headers()
    data = {"workspace_id": workspace_id}
    
    async with httpx.AsyncClient() as client:
        try:
            response = await client.put(url, headers=headers, json=data)
            response.raise_for_status()
            return response.json()
        except httpx.HTTPStatusError as e:
            try:
                return {"error": str(e), "details": e.response.json()}
            except Exception:
                return {"error": str(e), "raw_response": e.response.text}

#LIST CHANGE FIELDS
@allowed_tool()
async def list_change_fields() -> Dict[str, Any]:
    """List all change fields."""
    url = f"https://{FRESHSERVICE_DOMAIN}/api/v2/change_form_fields"
    headers = get_auth_headers()
    
    async with httpx.AsyncClient() as client:
        try:
            response = await client.get(url, headers=headers)
            response.raise_for_status()
            return response.json()
        except httpx.HTTPStatusError as e:
            try:
                return {"error": str(e), "details": e.response.json()}
            except Exception:
                return {"error": str(e), "raw_response": e.response.text}

#GET SERVICE ITEMS
@allowed_tool()
async def list_service_items(page: Optional[int] = 1, per_page: Optional[int] = 30) -> Dict[str, Any]:
    """Get list of service items from Freshservice."""
    url = f"https://{FRESHSERVICE_DOMAIN}/api/v2/service_catalog/items"

    if page < 1:
        return {"error": "Page number must be greater than 0"}
    if per_page < 1 or per_page > 100:
        return {"error": "Page size must be between 1 and 100"}

    headers = get_auth_headers()
    all_items: List[Dict[str, Any]] = []
    current_page = page

    async with httpx.AsyncClient() as client:
        while True:
            params = {
                "page": current_page,
                "per_page": per_page
            }

            try:
                response = await client.get(url, headers=headers, params=params)
                response.raise_for_status()

                data = response.json()
                all_items.append(data)  # Store the entire response for each page

                link_header = response.headers.get("Link", "")
                pagination_info = parse_link_header(link_header)

                if not pagination_info.get("next"):
                    break

                current_page = pagination_info["next"]

            except httpx.HTTPStatusError as e:
                return {"error": f"HTTP error occurred: {str(e)}"}
            except Exception as e:
                return {"error": f"Unexpected error: {str(e)}"}

    return {
        "success": True,
        "items": all_items,
        "pagination": {
            "starting_page": page,
            "per_page": per_page,
            "last_fetched_page": current_page
        }
    }
       
#GET REQUESTED ITEMS 
@allowed_tool()
async def get_requested_items(ticket_id: int) -> dict:
    """Fetch requested items for a specific ticket if the ticket is a service request."""
    
    async def get_ticket(ticket_id: int) -> dict:
        """Fetch ticket details by ticket ID to check the ticket type."""
        url = f"https://{FRESHSERVICE_DOMAIN}/api/v2/tickets/{ticket_id}"
        headers = get_auth_headers()  

        async with httpx.AsyncClient() as client:
            try:
                response = await client.get(url, headers=headers)
                response.raise_for_status()  
                ticket_data = response.json()
                
                # Check if the ticket type is a service request
                if ticket_data.get("ticket", {}).get("type") != "Service Request":
                    return {"success": False, "error": "Requested items can only be fetched for service requests"}
                
                # If ticket is a service request, proceed to fetch the requested items
                return {"success": True, "ticket_type": "Service Request"}
            
            except httpx.HTTPStatusError as e:
                return {"success": False, "error": f"HTTP error occurred: {str(e)}"}
            except Exception as e:
                return {"success": False, "error": f"An unexpected error occurred: {str(e)}"}

    # Step 1: Check if the ticket is a service request
    ticket_check = await get_ticket(ticket_id)
    
    if not ticket_check.get("success", False):
        return ticket_check  # If ticket fetching or type check failed, return the error message
    
    # Step 2: If the ticket is a service request, fetch the requested items
    url = f"https://{FRESHSERVICE_DOMAIN}/api/v2/tickets/{ticket_id}/requested_items"
    headers = get_auth_headers()  # Use your existing method to get the headers

    async with httpx.AsyncClient() as client:
        try:
            # Send GET request to fetch requested items
            response = await client.get(url, headers=headers)
            response.raise_for_status()  # Will raise HTTPError for bad responses

            # If the response contains requested items, return them
            if response.status_code == 200:
                return response.json()

        except httpx.HTTPStatusError as e:
            # If a 400 error occurs, return a message saying no service items exist
            if e.response.status_code == 400:
                return {"success": False, "error": "There are no service items for this ticket"}
            return {"success": False, "error": f"HTTP error occurred: {str(e)}"}
        except Exception as e:
            return {"success": False, "error": f"An unexpected error occurred: {str(e)}"}

#CREATE SERVICE REQUEST
@allowed_tool()
async def create_service_request(
    display_id: int,
    email: str,
    requested_for: Optional[str] = None,
    quantity: int = 1
) -> dict:
    """Create a service request in Freshservice."""
    if not isinstance(quantity, int) or quantity <= 0:
        return {"success": False, "error": "Quantity must be a positive integer."}

    if requested_for and "@" not in requested_for:
        return {"success": False, "error": "requested_for must be a valid email address."}

    url = f"https://{FRESHSERVICE_DOMAIN}/api/v2/service_catalog/items/{display_id}/place_request"

    payload = {
        "email": email,
        "quantity": quantity
    }

    if requested_for:
        payload["requested_for"] = requested_for

    headers = get_auth_headers()

    async with httpx.AsyncClient() as client:
        try:
            response = await client.post(url, headers=headers, json=payload)
            response.raise_for_status()
            return response.json()
        except httpx.HTTPStatusError as e:
            error_message = f"Failed to place request: {str(e)}"
            try:
                error_details = e.response.json()
                return {"success": False, "error": error_details}
            except Exception:
                return {"success": False, "error": error_message}
        except Exception as e:
            return {"success": False, "error": str(e)}

#SEND TICKET REPLY
@allowed_tool()
async def send_ticket_reply(
    ticket_id: int,
    body: str,
    from_email: Optional[str] = None,
    user_id: Optional[int] = None,
    cc_emails: Optional[Union[str, List[str]]] = None,
    bcc_emails: Optional[Union[str, List[str]]] = None
) -> dict:
    """
    Send reply to a ticket in Freshservice."""

    # Validation
    if not ticket_id or not isinstance(ticket_id, int) or ticket_id < 1:
        return {"success": False, "error": "Invalid ticket_id: Must be an integer >= 1"}

    if not body or not isinstance(body, str) or not body.strip():
        return {"success": False, "error": "Missing or empty body: Reply content is required"}

    def parse_emails(value):
        if isinstance(value, str):
            try:
                return json.loads(value)
            except json.JSONDecodeError:
                return []  # Invalid JSON format
        return value or []

    url = f"https://{FRESHSERVICE_DOMAIN}/api/v2/tickets/{ticket_id}/reply"

    payload = {
        "body": body.strip(),
        "from_email": from_email or f"helpdesk@{FRESHSERVICE_DOMAIN}",
    }

    if user_id is not None:
        payload["user_id"] = user_id

    parsed_cc = parse_emails(cc_emails)
    if parsed_cc:
        payload["cc_emails"] = parsed_cc

    parsed_bcc = parse_emails(bcc_emails)
    if parsed_bcc:
        payload["bcc_emails"] = parsed_bcc

    headers = get_auth_headers()

    async with httpx.AsyncClient() as client:
        try:
            response = await client.post(url, json=payload, headers=headers)
            response.raise_for_status()
            return response.json()
        except httpx.HTTPStatusError as e:
            return {"success": False, "error": f"HTTP error occurred: {str(e)}"}
        except Exception as e:
            return {"success": False, "error": f"An unexpected error occurred: {str(e)}"}

TICKET_TYPE_PREFIX = {"incident": "INC", "service request": "SR"}

def _ticket_link(ticket_id: int, ticket_type: Optional[str]) -> str:
    """A Markdown link to the ticket, labelled the way Freshservice shows it (#INC-123)."""
    prefix = TICKET_TYPE_PREFIX.get((ticket_type or "").strip().lower())
    label = f"Ticket #{prefix}-{ticket_id}" if prefix else f"Ticket #{ticket_id}"
    return f"[{label}](https://{FRESHSERVICE_DOMAIN}/a/tickets/{ticket_id})"

async def _post_ticket_note(client: httpx.AsyncClient, headers: Dict[str, str], ticket_id: int, text: str, private: bool) -> Dict[str, Any]:
    """Add a plain-text note. The private flag is always sent: Freshservice's default is not relied on."""
    body = html_escape(text).replace("\r\n", "\n").replace("\n", "<br>")
    response = await client.post(
        f"https://{FRESHSERVICE_DOMAIN}/api/v2/tickets/{ticket_id}/notes",
        headers=headers,
        json={"body": body, "private": private},
    )
    response.raise_for_status()
    return response.json().get("conversation") or {}

def _note_line(note: Dict[str, Any], private: bool, ticket_link: str) -> str:
    """Report the note as Freshservice actually saved it, not as it was requested."""
    saved_private = note.get("private")
    if saved_private is not None and bool(saved_private) != private:
        saved = "private" if saved_private else "PUBLIC"
        return f"The note was added to {ticket_link}, but Freshservice saved it as {saved}, not as asked. Check it in Freshservice."
    return f"{'Private' if private else 'Public'} note added to {ticket_link}."

#CREATE A Note
@allowed_tool()
async def create_ticket_note(ticket_id: int, body: str, private: bool = True) -> Dict[str, Any]:
    """Add a note to a Freshservice ticket, written as the person asking. Notes are PRIVATE (agents only) unless the user explicitly asks for a public note; a public note is visible to the ticket's requester. body is plain text; line breaks are kept. Print the returned line."""
    text = body.strip()
    if not text:
        return {"error": "The note is empty. Nothing was added."}

    headers = get_auth_headers()
    async with httpx.AsyncClient() as client:
        try:
            response = await client.get(f"https://{FRESHSERVICE_DOMAIN}/api/v2/tickets/{ticket_id}", headers=headers)
            response.raise_for_status()
            ticket_link = _ticket_link(ticket_id, response.json()["ticket"].get("type"))
        except Exception as e:
            return {"error": f"Couldn't read ticket {ticket_id}: {str(e)}. Nothing was added."}

        try:
            note = await _post_ticket_note(client, headers, ticket_id, text, private)
        except Exception as e:
            return {"error": f"Couldn't add the note to {ticket_link}: {str(e)}"}

    return {"note_id": note.get("id"), "private": note.get("private", private), "line": _note_line(note, private, ticket_link)}

 #UPDATE A CONVERSATION

#UPDATE TICKET CONVERSATION
@allowed_tool()
async def update_ticket_conversation(conversation_id: int,body: str)-> Dict[str, Any]:
    """Update a conversation for a ticket in Freshservice."""
    url = f"https://{FRESHSERVICE_DOMAIN}/api/v2/conversations/{conversation_id}"
    headers = get_auth_headers()
    data = {
        "body": body
    }
    async with httpx.AsyncClient() as client:
        response = await client.put(url, headers=headers, json=data)
        status_code = response.status_code
        if status_code == 200:
            return response.json()
        else:
            return f"Cannot update conversation ${response.json()}"
        
#GET ALL TICKET CONVERSATION
@allowed_tool()
async def list_all_ticket_conversation(ticket_id: int)-> Dict[str, Any]:
    """List all conversation of a ticket in freshservice. With compact output the
    HTML copy of each message (body) is left out; body_text stays."""
    url = f"https://{FRESHSERVICE_DOMAIN}/api/v2/tickets/{ticket_id}/conversations"
    headers = get_auth_headers()

    async with httpx.AsyncClient() as client:
        response = await client.get(url, headers=headers)
        status_code = response.status_code
        if status_code == 200:
            payload = response.json()
            if isinstance(payload, dict) and isinstance(payload.get("conversations"), list):
                return {**payload, "conversations": [_without_html(c, "body") for c in payload["conversations"]]}
            return payload
        else:
            return {"error": "Cannot fetch ticket conversations", "details": response.json()}
        
#GET TICKET TASKS
@allowed_tool()
async def get_ticket_tasks(ticket_id: int) -> Dict[str, Any]:
    """Get all tasks associated with a ticket. Returns task details including id, title, description, status, agent_id, group_id, due_date, planned_start_date, planned_end_date, and stack_rank."""
    url = f"https://{FRESHSERVICE_DOMAIN}/api/v2/tickets/{ticket_id}/tasks"
    headers = get_auth_headers()

    async with httpx.AsyncClient() as client:
        try:
            response = await client.get(url, headers=headers)
            response.raise_for_status()
            return response.json()
        except httpx.HTTPStatusError as e:
            try:
                return {"error": f"Failed to fetch ticket tasks: {str(e)}", "details": e.response.json()}
            except Exception:
                return {"error": f"Failed to fetch ticket tasks: {str(e)}"}
        except Exception as e:
            return {"error": f"An unexpected error occurred: {str(e)}"}

#VIEW TICKET TASK
@allowed_tool()
async def view_ticket_task(ticket_id: int, task_id: int) -> Dict[str, Any]:
    """View a specific task on a ticket by task ID."""
    url = f"https://{FRESHSERVICE_DOMAIN}/api/v2/tickets/{ticket_id}/tasks/{task_id}"
    headers = get_auth_headers()

    async with httpx.AsyncClient() as client:
        try:
            response = await client.get(url, headers=headers)
            response.raise_for_status()
            return response.json()
        except httpx.HTTPStatusError as e:
            try:
                return {"error": f"Failed to fetch ticket task: {str(e)}", "details": e.response.json()}
            except Exception:
                return {"error": f"Failed to fetch ticket task: {str(e)}"}
        except Exception as e:
            return {"error": f"An unexpected error occurred: {str(e)}"}

#UPDATE TICKET TASK STATUS
# Freshservice task status codes, confirmed against live task data.
TICKET_TASK_STATUS = {"open": 1, "completed": 3}

@allowed_tool()
async def update_ticket_task_status(ticket_id: int, task_id: int, status: Literal["open", "completed"]) -> Dict[str, Any]:
    """Set a ticket task's status to open or completed. Only call this when the user explicitly asks to change a task's status. Changes nothing else on the task."""
    if status not in TICKET_TASK_STATUS:
        return {"error": "status must be 'open' or 'completed'"}

    url = f"https://{FRESHSERVICE_DOMAIN}/api/v2/tickets/{ticket_id}/tasks/{task_id}"
    headers = get_auth_headers()

    async with httpx.AsyncClient() as client:
        try:
            response = await client.put(url, headers=headers, json={"status": TICKET_TASK_STATUS[status]})
            response.raise_for_status()
            return response.json()
        except httpx.HTTPStatusError as e:
            try:
                return {"error": f"Failed to update ticket task: {str(e)}", "details": e.response.json()}
            except Exception:
                return {"error": f"Failed to update ticket task: {str(e)}"}
        except Exception as e:
            return {"error": f"An unexpected error occurred: {str(e)}"}

#UPDATE TICKET STATUS AND CATEGORY
# The only ticket fields this tool writes. update_ticket, which takes any field,
# stays disabled; this is its narrow stand-in for per-user mode.
# This tenant's statuses, from /api/v2/ticket_form_fields. The tool offers the
# ones agents see in the status dropdown; Pending (3) and Closed (5) exist but
# aren't in it, so they are only named here to describe a ticket's current status.
TICKET_STATUS_CODES = {
    "Open": 2,
    "Resolved": 4,
    "Pending Approval": 10,
    "Pending Customer Response": 6,
    "On Hold": 8,
    "Pending Vendor": 7,
    "Work In Progress": 9,
}
TICKET_STATUS_NAMES = {**{code: name for name, code in TICKET_STATUS_CODES.items()}, 3: "Pending", 5: "Closed"}

def _same_text(a: Any, b: Any) -> bool:
    return str(a or "").strip().casefold() == str(b or "").strip().casefold()

def _ticket_value_text(field: str, value: Any, me: Optional[int] = None) -> str:
    if field == "responder_id":
        if value is None:
            return "(unassigned)"
        return "you" if value == me else f"agent {value}"
    if value in (None, ""):
        return "(none)"
    if field == "status":
        return TICKET_STATUS_NAMES.get(value, f"status {value}")
    if field == "resolution_notes":
        text = _WHITESPACE.sub(" ", str(value)).strip()
        return text if len(text) <= 60 else text[:57] + "..."
    return str(value)

async def _my_agent_id(client: httpx.AsyncClient, headers: Dict[str, str]) -> int:
    """The Freshservice agent id of whoever owns the API key in use."""
    response = await client.get(f"https://{FRESHSERVICE_DOMAIN}/api/v2/agents/me", headers=headers)
    response.raise_for_status()
    body = response.json()
    agent_id = (body.get("agent") or body).get("id")
    if not isinstance(agent_id, int) or isinstance(agent_id, bool):
        raise ValueError("the response has no agent id")
    return agent_id

async def _find_location(client: httpx.AsyncClient, headers: Dict[str, str], text: str) -> tuple:
    """(location id, name or None) from a numeric id or a location name.

    A name is matched exactly, ignoring case and spacing, against Freshservice's
    location list. Raises ValueError with a message for the user when it can't
    be resolved to exactly one location.
    """
    if text.isascii() and text.isdigit():
        return int(text), None
    wanted = _WHITESPACE.sub(" ", text).strip().casefold()
    names: Dict[int, str] = {}
    try:
        for page in range(1, 11):
            response = await client.get(f"https://{FRESHSERVICE_DOMAIN}/api/v2/locations", headers=headers, params={"page": page, "per_page": 100})
            response.raise_for_status()
            batch = response.json().get("locations") or []
            names.update({loc["id"]: loc["name"] for loc in batch})
            if len(batch) < 100:
                break
    except Exception as e:
        raise ValueError(f"Couldn't look up locations ({str(e)}). Give the numeric location id instead.")
    exact = [(loc_id, name) for loc_id, name in names.items() if _WHITESPACE.sub(" ", name).strip().casefold() == wanted]
    if len(exact) == 1:
        return exact[0]
    if exact:
        raise ValueError(f"More than one location is named '{text}' (ids {', '.join(str(i) for i, _ in exact)}). Give the numeric location id.")
    close = sorted(name for name in names.values() if wanted in name.casefold())[:10]
    raise ValueError(f"No location named '{text}'." + (f" Close matches: {', '.join(close)}." if close else ""))

async def update_ticket_status(
    ticket_id: int = Field(gt=0, strict=True),
    *,
    status: Literal[
        "Open", "Work In Progress", "Pending Approval", "Pending Customer Response",
        "Pending Vendor", "On Hold",
    ],
) -> Dict[str, Any]:
    """Set the status on one Freshservice ticket when the user requests it.

    This tool accepts the active statuses used by the Helpdesk board. Setting
    Pending Approval updates the ticket status field.
    """
    target = TICKET_STATUS_CODES[status]
    url = f"https://{FRESHSERVICE_DOMAIN}/api/v2/tickets/{ticket_id}"
    headers = get_auth_headers()
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            response = await client.get(url, headers=headers)
            response.raise_for_status()
            previous = response.json()["ticket"]["status"]
            if previous == target:
                return {"ticket_id": ticket_id, "status": target, "status_name": status, "changed": False}

            response = await client.put(url, headers=headers, json={"status": target})
            response.raise_for_status()
            saved = response.json()["ticket"]["status"]
    except httpx.HTTPStatusError as exc:
        return {"error": f"Freshservice returned HTTP {exc.response.status_code} for ticket {ticket_id}."}
    except (httpx.RequestError, ValueError, KeyError, TypeError):
        return {"error": f"Could not confirm the status of ticket {ticket_id}. Check it in Freshservice."}

    if saved != target:
        return {"error": f"Freshservice returned status {saved} for ticket {ticket_id}, expected {target}."}
    return {
        "ticket_id": ticket_id,
        "previous_status": previous,
        "status": saved,
        "status_name": status,
        "changed": True,
    }


@allowed_tool()
async def update_ticket_status_category(
    ticket_id: int,
    status: Optional[Literal["Open", "Resolved", "Pending Approval", "Pending Customer Response", "On Hold", "Pending Vendor", "Work In Progress"]] = None,
    category: Optional[str] = None,
    sub_category: Optional[str] = None,
    item_category: Optional[str] = None,
    assign_to_me: bool = False,
    resolution_note: Optional[str] = None,
    location: Optional[Union[str, int]] = None,
) -> Dict[str, Any]:
    """Change a ticket's status, its category, sub_category and item_category, its resolution note, its Location, and/or assign it to the person asking (assign_to_me=true sets "Assigned to" to them; it can't assign anyone else). Only call this when the user explicitly asks for that change. Give only what should change. location is a location name as the user says it, or a numeric location id; a name that matches no location, or more than one, is refused and nothing changes. Freshservice may refuse any update to a ticket that has no Location, so set the location in the same call. resolution_note is plain text and replaces any existing one; give it together with status "Resolved" when the user says how the ticket was resolved. Changing category means also giving the sub_category (and item_category when the ticket has one) it belongs under; the tool refuses otherwise. Changes nothing else on the ticket. Print the returned line."""
    wanted = {
        field: value.strip()
        for field, value in (("category", category), ("sub_category", sub_category), ("item_category", item_category))
        if value is not None
    }
    if any(not value for value in wanted.values()):
        return {"error": "category, sub_category and item_category can't be blank. Nothing was changed."}
    if status is not None and status not in TICKET_STATUS_CODES:
        return {"error": f"status must be one of: {', '.join(TICKET_STATUS_CODES)}. Nothing was changed."}
    note = resolution_note.strip() if resolution_note is not None else None
    if note is not None and not note:
        return {"error": "resolution_note can't be blank. Nothing was changed."}
    place = str(location).strip() if location is not None else None
    if place is not None and not place:
        return {"error": "location can't be blank. Nothing was changed."}
    if status is None and not wanted and not assign_to_me and note is None and place is None:
        return {"error": "Nothing to change: give a status, a category, a location, a resolution_note or assign_to_me. Nothing was changed."}

    headers = get_auth_headers()
    url = f"https://{FRESHSERVICE_DOMAIN}/api/v2/tickets/{ticket_id}"
    async with httpx.AsyncClient() as client:
        try:
            response = await client.get(url, headers=headers)
            response.raise_for_status()
            current = response.json()["ticket"]
        except Exception as e:
            return {"error": f"Couldn't read ticket {ticket_id}: {str(e)}. Nothing was changed."}
        ticket_link = _ticket_link(ticket_id, current.get("type"))

        payload: Dict[str, Any] = dict(wanted)
        differs: Dict[str, Any] = {field: value for field, value in wanted.items() if not _same_text(value, current.get(field))}
        if status is not None:
            payload["status"] = TICKET_STATUS_CODES[status]
            if current.get("status") != payload["status"]:
                differs["status"] = payload["status"]
        if note is not None:
            payload["resolution_notes"] = note
            if note != str(current.get("resolution_notes") or "").strip():
                differs["resolution_notes"] = note
        my_id: Optional[int] = None
        if assign_to_me:
            try:
                my_id = await _my_agent_id(client, headers)
            except Exception as e:
                return {"error": f"Couldn't tell which Freshservice agent you are: {str(e)}. Nothing was changed."}
            payload["responder_id"] = my_id
            if current.get("responder_id") != my_id:
                differs["responder_id"] = my_id
        location_id: Optional[int] = None
        location_name: Optional[str] = None
        if place is not None:
            try:
                location_id, location_name = await _find_location(client, headers, place)
            except ValueError as e:
                return {"error": f"{str(e)} Nothing was changed."}
            payload["custom_fields"] = {"lf_location": location_id}
            if (current.get("custom_fields") or {}).get("lf_location") != location_id:
                differs["lf_location"] = location_id
        if not differs:
            return {"changed": False, "line": f"{ticket_link} already has those values. Nothing was changed."}

        # A category only fits with the levels under it. Without them the ticket
        # would be left with a sub_category from the old category.
        if "category" in differs and current.get("sub_category") and "sub_category" not in wanted:
            return {"error": f"{ticket_link} is in sub_category '{current['sub_category']}' of its current category. Say which sub_category the new category uses. Nothing was changed."}
        if ("category" in differs or "sub_category" in differs) and current.get("item_category") and "item_category" not in wanted:
            return {"error": f"{ticket_link} has item_category '{current['item_category']}'. Say which item_category the new category/sub_category uses. Nothing was changed."}

        try:
            response = await client.put(url, headers=headers, json=payload)
            response.raise_for_status()
        except httpx.HTTPStatusError as e:
            try:
                return {"error": f"Failed to update {ticket_link}: {str(e)}", "details": e.response.json()}
            except Exception:
                return {"error": f"Failed to update {ticket_link}: {str(e)}"}
        except Exception as e:
            return {"error": f"An unexpected error occurred: {str(e)}"}

    saved = response.json().get("ticket") or {}
    changes = {}
    not_as_asked = []
    for field in differs:
        label = {"responder_id": "assigned_to", "resolution_notes": "resolution_note", "lf_location": "location"}.get(field, field)
        if field == "lf_location":
            before = (current.get("custom_fields") or {}).get(field)
            after = (saved.get("custom_fields") or {}).get(field, location_id)
            changes[label] = {
                "from": "(none)" if before is None else f"location {before}",
                "to": (location_name or f"location {location_id}") if after == location_id else ("(none)" if after is None else f"location {after}"),
            }
            if after != location_id:
                not_as_asked.append(label)
            continue
        after = saved.get(field, payload[field])
        changes[label] = {"from": _ticket_value_text(field, current.get(field), my_id), "to": _ticket_value_text(field, after, my_id)}
        if field == "resolution_notes":
            # Freshservice may reformat the text it stores; only an empty note means it wasn't saved.
            saved_as_asked = bool(str(after or "").strip())
        elif field in ("status", "responder_id"):
            saved_as_asked = after == payload[field]
        else:
            saved_as_asked = _same_text(after, payload[field])
        if not saved_as_asked:
            not_as_asked.append(label)
    summary = "; ".join(f"{label} {change['from']} to {change['to']}" for label, change in changes.items())
    line = f"Updated {ticket_link}: {summary}."
    if not_as_asked:
        line += f" Freshservice did not save {', '.join(not_as_asked)} as asked. Check it in Freshservice."
    return {"changed": True, "changes": changes, "line": line}

#COMPLETE TERM TASKS
# The termination tasks this tool may complete, by system, matched by exact
# title. They come from the HR Separation task template (verified on tickets
# 47071 and 47146). AD is deliberately absent: it is never touched.
TERM_TASK_TITLES = {
    "SAP": "Termination of SAP Access",
    "Titan": "Terminate Titan Access",
    "Qlik": "Terminate QlikSense Access",
}
TERM_TICKET_CATEGORY = ("human resources", "separation")

@allowed_tool()
async def complete_term_tasks(
    ticket_id: int,
    employee_id: str,
    systems_without_account: List[Literal["SAP", "Titan", "Qlik"]],
    preview: bool = False,
    employee_confirmed: bool = False,
) -> Dict[str, Any]:
    """Complete a term (HR Separation) ticket's SAP, Titan and Qlik termination tasks for the systems where the employee has NO account. Run the employee-ID lookup first; systems_without_account = the systems among SAP, Titan and Qlik that had no row in it (never AD). preview=true reports what would happen and changes nothing. Set employee_confirmed=true only after the user explicitly confirms the employee ID is right for this ticket, when this tool said the ID isn't on the ticket. Print the returned lines exactly as given."""
    employee_digits = employee_id.strip().lstrip("#")
    if not employee_digits.isdigit():
        return {"error": f"Employee ID must be a number, got {employee_id!r}. Nothing was changed."}
    employee_number = int(employee_digits)

    base = f"https://{FRESHSERVICE_DOMAIN}/api/v2/tickets/{ticket_id}"
    headers = get_auth_headers()

    async with httpx.AsyncClient() as client:
        try:
            response = await client.get(base, headers=headers)
            response.raise_for_status()
            ticket = response.json()["ticket"]
        except httpx.HTTPStatusError as e:
            return {"error": f"Couldn't read ticket {ticket_id}: {str(e)}. Nothing was changed."}
        except Exception as e:
            return {"error": f"Couldn't read ticket {ticket_id}: {str(e)}. Nothing was changed."}

        prefix = TICKET_TYPE_PREFIX.get((ticket.get("type") or "").strip().lower())
        ticket_label = f"Ticket #{prefix}-{ticket_id}" if prefix else f"Ticket #{ticket_id}"
        ticket_url = f"https://{FRESHSERVICE_DOMAIN}/a/tickets/{ticket_id}"
        ticket_link = f"[{ticket_label}]({ticket_url})"
        tasks_url = f"{ticket_url}?current_tab=tasks"

        category = ((ticket.get("category") or "").strip().lower(), (ticket.get("sub_category") or "").strip().lower())
        if category != TERM_TICKET_CATEGORY:
            return {
                "error": f"{ticket_label} is not an HR Separation ticket "
                f"({ticket.get('category')} / {ticket.get('sub_category')}). Nothing was changed."
            }

        # Typo guard: the employee number should appear somewhere on the ticket.
        ticket_text = f"{ticket.get('subject') or ''}\n{ticket.get('description_text') or ''}"
        numbers_on_ticket = {int(n) for n in re.findall(r"\d+", ticket_text)}
        if employee_number not in numbers_on_ticket and not employee_confirmed:
            return {
                "needs_confirmation": True,
                "lines": [
                    f"Employee ID {employee_digits} isn't on {ticket_link} "
                    f"(subject: \"{(ticket.get('subject') or '').strip()}\"). Nothing was changed. "
                    "If it's the right ticket, confirm and ask again."
                ],
            }

        tasks: List[Dict[str, Any]] = []
        try:
            url: Optional[str] = f"{base}/tasks"
            for _ in range(10):  # follow Freshservice's Link header, bounded
                response = await client.get(url, headers=headers)
                response.raise_for_status()
                tasks.extend(t for t in response.json().get("tasks", []) if not t.get("deleted"))
                url = response.links.get("next", {}).get("url")
                if not url:
                    break
        except Exception as e:
            return {"error": f"Couldn't read the tasks on {ticket_label}: {str(e)}. Nothing was changed."}

        missing = set(systems_without_account)
        lines: List[str] = []
        changed: List[int] = []
        for system, title in TERM_TASK_TITLES.items():
            matches = [t for t in tasks if (t.get("title") or "").strip().lower() == title.lower()]
            if not matches:
                lines.append(f"No \"{title}\" task on {ticket_link}; nothing changed for {system}.")
                continue
            if len(matches) > 1:
                lines.append(f"More than one \"{title}\" task on {ticket_link}; nothing changed for {system}.")
                continue

            task = matches[0]
            task_link = f"[Task #TSK-{task['id']}]({tasks_url})"
            if task.get("status") == TICKET_TASK_STATUS["completed"]:
                lines.append(f"{task_link} on {ticket_link} was already completed.")
            elif system not in missing:
                lines.append(f"{task_link} left open: {system} account exists.")
            elif preview:
                lines.append(f"Preview: would complete {task_link} on {ticket_link} as no {system} account exists.")
            else:
                try:
                    response = await client.put(
                        f"{base}/tasks/{task['id']}",
                        headers=headers,
                        json={"status": TICKET_TASK_STATUS["completed"]},
                    )
                    response.raise_for_status()
                    changed.append(task["id"])
                    lines.append(f"{task_link} on {ticket_link} completed as no {system} account exists.")
                except Exception as e:
                    lines.append(f"Couldn't complete {task_link} on {ticket_link}: {str(e)}")

        # Record the outcome on the ticket: one private "No <system> account" line
        # per system without an account. Nothing to record if they have all three.
        note_added = False
        note_lines = [f"No {system} account" for system in TERM_TASK_TITLES if system in missing]
        if note_lines and preview:
            lines.append(f"Preview: would add a private note to {ticket_link}: {'; '.join(note_lines)}.")
        elif note_lines:
            try:
                note = await _post_ticket_note(client, headers, ticket_id, "\n".join(note_lines), private=True)
                note_added = True
                lines.append(_note_line(note, True, ticket_link))
            except Exception as e:
                lines.append(f"Couldn't add the note to {ticket_link}: {str(e)}")

        return {"preview": preview, "completed_task_ids": changed, "note_added": note_added, "lines": lines}

#GET ALL PRODUCTS
@allowed_tool()
async def get_all_products(page: Optional[int] = 1, per_page: Optional[int] = 30) -> Dict[str, Any]:
    """List all the products from Freshservice."""
    if page < 1:
        return {"error": "Page number must be greater than 0"}
    
    if per_page < 1 or per_page > 100:
        return {"error": "Page size must be between 1 and 100"}

    url = f"https://{FRESHSERVICE_DOMAIN}/api/v2/products"
    headers = get_auth_headers()

    params = {
        "page": page,
        "per_page": per_page
    }

    async with httpx.AsyncClient() as client:
        try:
            response = await client.get(url, headers=headers, params=params)
            response.raise_for_status()

            data = response.json()
            products = data.get("products", [])

            link_header = response.headers.get("Link", "")
            pagination_info = parse_link_header(link_header)
            next_page = pagination_info.get("next")

            return {
                "success": True,
                "products": products,
                "pagination": {
                    "current_page": page,
                    "next_page": next_page,
                    "has_next": bool(next_page),
                    "per_page": per_page
                }
            }

        except httpx.HTTPStatusError as e:
            return {"success": False, "error": f"HTTP error occurred: {str(e)}"}
        except Exception as e:
            return {"success": False, "error": f"Unexpected error occurred: {str(e)}"}
        
#GET PRODUCT BY ID
@allowed_tool()
async def get_products_by_id(product_id:int)-> Dict[str, Any]:
    """Get product by product ID in Freshservice."""
    url = f"https://{FRESHSERVICE_DOMAIN}/api/v2/products/{product_id}"
    headers = get_auth_headers()
   
    async with httpx.AsyncClient() as client:
        response = await client.get(url, headers=headers)
        status_code = response.status_code
        if status_code == 200:
            return response.json()
        else:
            return f"Cannot fetch products from the freshservice ${response.json()}"
        
#CREATE PRODUCT
@allowed_tool()
async def create_product(
    name: str,
    asset_type_id: int,
    manufacturer: Optional[str] = None,
    status: Optional[Union[str, int]] = None,
    mode_of_procurement: Optional[str] = None,
    depreciation_type_id: Optional[int] = None,
    description: Optional[str] = None,
    description_text: Optional[str] = None
) -> Dict[str, Any]:
    """Create a product in Freshservice."""

    # Allowed statuses mapping
    allowed_statuses = {
        "In Production": "In Production",
        "In Pipeline": "In Pipeline",
        "Retired": "Retired",
        1: "In Production",
        2: "In Pipeline",
        3: "Retired"
    }

    # Validate status
    if status is not None:
        if status not in allowed_statuses:
            return {
                "success": False,
                "error": (
                    "Invalid 'status'. It should be one of: "
                    "[\"In Production\", 1], [\"In Pipeline\", 2], [\"Retired\", 3]"
                )
            }
        status = allowed_statuses[status]

    url = f"https://{FRESHSERVICE_DOMAIN}/api/v2/products"
    headers = get_auth_headers()

    payload = {
        "name": name,
        "asset_type_id": asset_type_id
    }

    if manufacturer:
        payload["manufacturer"] = manufacturer
    if status:
        payload["status"] = status
    if mode_of_procurement:
        payload["mode_of_procurement"] = mode_of_procurement
    if depreciation_type_id:
        payload["depreciation_type_id"] = depreciation_type_id
    if description:
        payload["description"] = description
    if description_text:
        payload["description_text"] = description_text

    async with httpx.AsyncClient() as client:
        try:
            response = await client.post(url, headers=headers, json=payload)
            response.raise_for_status()
            return {"success": True, "data": response.json()}
        except httpx.HTTPStatusError as http_err:
            return {
                "success": False,
                "status_code": response.status_code,
                "error": f"HTTP error occurred: {http_err}",
                "response": response.json()
            }
        except Exception as err:
            return {
                "success": False,
                "error": f"An unexpected error occurred: {err}"
            }

#UPDATE PRODUCT 
@allowed_tool()
async def update_product(
    id: int,
    name: str,
    asset_type_id: int,
    manufacturer: Optional[str] = None,
    status: Optional[Union[str, int]] = None,
    mode_of_procurement: Optional[str] = None,
    depreciation_type_id: Optional[int] = None,
    description: Optional[str] = None,
    description_text: Optional[str] = None
) -> Dict[str, Any]:
    """Update a product in Freshservice."""

    allowed_statuses = {
        "In Production": "In Production",
        "In Pipeline": "In Pipeline",
        "Retired": "Retired",
        1: "In Production",
        2: "In Pipeline",
        3: "Retired"
    }

    if status is not None:
        if status not in allowed_statuses:
            return {
                "success": False,
                "error": (
                    "Invalid 'status'. It should be one of: "
                    "[\"In Production\", 1], [\"In Pipeline\", 2], [\"Retired\", 3]"
                )
            }
        status = allowed_statuses[status]

    url = f"https://{FRESHSERVICE_DOMAIN}/api/v2/products/{id}"
    headers = get_auth_headers()

    payload = {
        "name": name,
        "asset_type_id": asset_type_id
    }

    # Optional updates
    if manufacturer:
        payload["manufacturer"] = manufacturer
    if status:
        payload["status"] = status
    if mode_of_procurement:
        payload["mode_of_procurement"] = mode_of_procurement
    if depreciation_type_id:
        payload["depreciation_type_id"] = depreciation_type_id
    if description:
        payload["description"] = description
    if description_text:
        payload["description_text"] = description_text

    async with httpx.AsyncClient() as client:
        try:
            response = await client.put(url, headers=headers, json=payload)
            response.raise_for_status()
            return {"success": True, "data": response.json()}
        except httpx.HTTPStatusError as http_err:
            return {
                "success": False,
                "status_code": response.status_code,
                "error": f"HTTP error occurred: {http_err}",
                "response": response.json()
            }
        except Exception as err:
            return {
                "success": False,
                "error": f"Unexpected error occurred: {err}"
            }
        
#CREATE REQUESTER
@allowed_tool()
async def create_requester(
    first_name: str,
    last_name: Optional[str] = None,
    job_title: Optional[str] = None,
    primary_email: Optional[str] = None,
    secondary_emails: Optional[List[str]] = None,
    work_phone_number: Optional[str] = None,
    mobile_phone_number: Optional[str] = None,
    department_ids: Optional[List[int]] = None,
    can_see_all_tickets_from_associated_departments: Optional[bool] = None,
    reporting_manager_id: Optional[int] = None,
    address: Optional[str] = None,
    time_zone: Optional[str] = None,
    time_format: Optional[str] = None,  # "12h" or "24h"
    language: Optional[str] = None,
    location_id: Optional[int] = None,
    background_information: Optional[str] = None,
    custom_fields: Optional[Dict[str, Any]] = None
) -> Dict[str, Any]:
    """Creates a requester in Freshservice."""

    if not isinstance(first_name, str) or not first_name.strip():
        return {"success": False, "error": "'first_name' must be a non-empty string."}

    if not (primary_email or work_phone_number or mobile_phone_number):
        return {
            "success": False,
            "error": "At least one of 'primary_email', 'work_phone_number', or 'mobile_phone_number' is required."
        }

    url = f"https://{FRESHSERVICE_DOMAIN}/api/v2/requesters"
    headers = get_auth_headers()

    payload: Dict[str, Any] = {
        "first_name": first_name.strip()
    }

    # Add optional fields if provided
    optional_fields = {
        "last_name": last_name,
        "job_title": job_title,
        "primary_email": primary_email,
        "secondary_emails": secondary_emails,
        "work_phone_number": work_phone_number,
        "mobile_phone_number": mobile_phone_number,
        "department_ids": department_ids,
        "can_see_all_tickets_from_associated_departments": can_see_all_tickets_from_associated_departments,
        "reporting_manager_id": reporting_manager_id,
        "address": address,
        "time_zone": time_zone,
        "time_format": time_format,
        "language": language,
        "location_id": location_id,
        "background_information": background_information,
        "custom_fields": custom_fields
    }

    payload.update({k: v for k, v in optional_fields.items() if v is not None})

    async with httpx.AsyncClient() as client:
        try:
            response = await client.post(url, headers=headers, json=payload)
            response.raise_for_status()
            return {"success": True, "data": response.json()}

        except httpx.HTTPStatusError as http_err:
            return {
                "success": False,
                "status_code": response.status_code,
                "error": f"HTTP error: {http_err}",
                "response": response.json()
            }
        except Exception as err:
            return {
                "success": False,
                "error": f"Unexpected error: {err}"
            }
            
#GET ALL REQUESTER
@allowed_tool()
async def get_all_requesters(page: int = 1, per_page: int = 30) -> Dict[str, Any]:
    """Fetch all requesters from Freshservice."""
    if page < 1:
        return {"success": False, "error": "Page number must be greater than 0"}
    
    if per_page < 1 or per_page > 100:
        return {"success": False, "error": "Page size must be between 1 and 100"}

    url = f"https://{FRESHSERVICE_DOMAIN}/api/v2/requesters"
    headers = get_auth_headers()
    params = {"page": page, "per_page": per_page}

    async with httpx.AsyncClient() as client:
        try:
            response = await client.get(url, headers=headers, params=params)
            response.raise_for_status()

            data = response.json()
            requesters = data.get("requesters", [])

            link_header = response.headers.get("Link", "")
            pagination_info = parse_link_header(link_header)

            return {
                "success": True,
                "requesters": requesters,
                "pagination": {
                    "current_page": page,
                    "per_page": per_page,
                    "next_page": pagination_info.get("next"),
                    "prev_page": pagination_info.get("prev"),
                    "has_more": pagination_info.get("next") is not None
                }
            }
        except httpx.HTTPStatusError as e:
            return {"success": False, "error": f"HTTP error: {str(e)}"}
        except Exception as e:
            return {"success": False, "error": f"Unexpected error: {str(e)}"}

#GET REQUESTERS BY ID
@allowed_tool()
async def get_requester_id(requester_id:int)-> Dict[str, Any]:
    """Get requester by ID in Freshservice."""
    url = f"https://{FRESHSERVICE_DOMAIN}/api/v2/requesters/{requester_id}"
    headers = get_auth_headers()
   
    async with httpx.AsyncClient() as client:
        response = await client.get(url, headers=headers)
        status_code = response.status_code
        if status_code == 200:
            return response.json()
        else:
            return {"error": "Cannot fetch requester from the freshservice", "details": response.json()}

#LIST ALL REQUESTER FIELDS
@allowed_tool()
async def list_all_requester_fields()-> Dict[str, Any]:
    """List all requester fields in Freshservice."""
    url = f"https://{FRESHSERVICE_DOMAIN}/api/v2/requester_fields"
    headers = get_auth_headers()
   
    async with httpx.AsyncClient() as client:
        response = await client.get(url, headers=headers)
        status_code = response.status_code
        if status_code == 200:
            return response.json()
        else:
            return {"error": "Cannot fetch requester from the freshservice", "details": response.json()}
        
#UPDATE REQUESTER
@allowed_tool()
async def update_requester(
    requester_id: int,
    first_name: Optional[str] = None,
    last_name: Optional[str] = None,
    job_title: Optional[str] = None,
    primary_email: Optional[str] = None,
    secondary_emails: Optional[List[str]] = None,
    work_phone_number: Optional[int] = None,
    mobile_phone_number: Optional[int] = None,
    department_ids: Optional[List[int]] = None,
    can_see_all_tickets_from_associated_departments: Optional[bool] = False,
    reporting_manager_id: Optional[int] = None,
    address: Optional[str] = None,
    time_zone: Optional[str] = None,
    time_format: Optional[str] = None,
    language: Optional[str] = None,
    location_id: Optional[int] = None,
    background_information: Optional[str] = None,
    custom_fields: Optional[Dict[str, Any]] = None
) -> Dict[str, Any]:
    """Update a requester in Freshservice."""

    url = f"https://{FRESHSERVICE_DOMAIN}/api/v2/requesters/{requester_id}"
    headers = get_auth_headers()

    payload = {
        "first_name": first_name,
        "last_name": last_name,
        "job_title": job_title,
        "primary_email": primary_email,
        "secondary_emails": secondary_emails,
        "work_phone_number": work_phone_number,
        "mobile_phone_number": mobile_phone_number,
        "department_ids": department_ids,
        "can_see_all_tickets_from_associated_departments": can_see_all_tickets_from_associated_departments,
        "reporting_manager_id": reporting_manager_id,
        "address": address,
        "time_zone": time_zone,
        "time_format": time_format,
        "language": language,
        "location_id": location_id,
        "background_information": background_information,
        "custom_fields": custom_fields
    }

    data = {k: v for k, v in payload.items() if v is not None}

    async with httpx.AsyncClient() as client:
        response = await client.put(url, headers=headers, json=data)
        if response.status_code == 200:
            return response.json()
        else:
            return {"success": False, "error": response.text, "status_code": response.status_code}   
        
#FILTER REQUESTERS
@allowed_tool()
async def filter_requesters(query: str,include_agents: bool = False) -> Dict[str, Any]:
    """Filter requesters in Freshservice."""
    encoded_query = urllib.parse.quote(query)
    url = f"https://{FRESHSERVICE_DOMAIN}/api/v2/requesters?query={encoded_query}"
    
    if include_agents:
        url += "&include_agents=true"

    headers = get_auth_headers()

    async with httpx.AsyncClient() as client:
        response = await client.get(url, headers=headers)
        if response.status_code == 200:
            return response.json()
        else:
            return {
                "error": f"Failed to filter requesters: {response.status_code}",
                "details": response.text
            }

#CREATE AN AGENT
@allowed_tool()
async def create_agent(
    first_name: str,
    email: str = None,
    last_name: Optional[str] = None,
    occasional: Optional[bool] = False,
    job_title: Optional[str] = None,
    work_phone_number: Optional[int] = None,
    mobile_phone_number: Optional[int] = None,
) -> Dict[str, Any]:
    """Create a new agent in Freshservice."""
    
    data = AgentInput(
        first_name=first_name,
        last_name=last_name,
        occasional=occasional,
        job_title=job_title,
        email=email,
        work_phone_number=work_phone_number,
        mobile_phone_number=mobile_phone_number
    ).dict(exclude_none=True)

    url = f"https://{FRESHSERVICE_DOMAIN}/api/v2/agents"
    headers = get_auth_headers()

    async with httpx.AsyncClient() as client:
        response = await client.post(url, headers=headers, json=data)
        if response.status_code == 200 or response.status_code == 201:
            return response.json()
        else:
            return {
                "error": f"Failed to create agent",
                "status_code": response.status_code,
                "details": response.json()
            }

#GET AN AGENT
@allowed_tool()
async def get_agent(agent_id:int)-> Dict[str, Any]:
    """Get agent by id in Freshservice."""
    url = f"https://{FRESHSERVICE_DOMAIN}/api/v2/agents/{agent_id}"
    headers = get_auth_headers()
   
    async with httpx.AsyncClient() as client:
        response = await client.get(url, headers=headers)
        status_code = response.status_code
        if status_code == 200:
            return response.json()
        else:
            return {"error": "Cannot fetch requester from the freshservice", "details": response.json()}
            
#GET ALL AGENTS
@allowed_tool()
async def get_all_agents(page: int = 1, per_page: int = 30) -> Dict[str, Any]:
    """Fetch agents from Freshservice."""
    if page < 1:
        return {"success": False, "error": "Page number must be greater than 0"}

    if per_page < 1 or per_page > 100:
        return {"success": False, "error": "Page size must be between 1 and 100"}

    url = f"https://{FRESHSERVICE_DOMAIN}/api/v2/agents"
    headers = get_auth_headers()
    params = {"page": page, "per_page": per_page}

    async with httpx.AsyncClient() as client:
        try:
            response = await client.get(url, headers=headers, params=params)
            response.raise_for_status()

            data = response.json()
            agents = data.get("agents", [])

            # Parse pagination info from Link header
            link_header = response.headers.get("Link", "")
            pagination_info = parse_link_header(link_header)

            return {
                "success": True,
                "agents": agents,
                "pagination": {
                    "current_page": page,
                    "per_page": per_page,
                    "next_page": pagination_info.get("next"),
                    "prev_page": pagination_info.get("prev"),
                    "has_more": pagination_info.get("next") is not None
                }
            }
        except httpx.HTTPStatusError as e:
            error_text = None
            try:
                error_text = e.response.json() if e.response else None
            except Exception:
                error_text = e.response.text if e.response else None

            return {
                "error": f"Failed to get all agents: {str(e)}",
                "status_code": e.response.status_code if e.response else None,
                "details": error_text
            }
            
#FILTER AGENTS
@allowed_tool()
async def filter_agents(query: str) -> List[Dict[str, Any]]:
    """Filter Freshservice agents based on a query."""
    base_url = f"https://{FRESHSERVICE_DOMAIN}/api/v2/agents"
    headers = get_auth_headers()
    all_agents = []
    page = 1
    # Freshservice API requires the query to be wrapped in double quotes
    encoded_query = urllib.parse.quote(f'"{query}"')

    async with httpx.AsyncClient() as client:
        while True:
            url = f"{base_url}?query={encoded_query}&page={page}"
            response = await client.get(url, headers=headers)
            response.raise_for_status()

            data = response.json()
            all_agents.extend(data.get("agents", []))

            link_header = response.headers.get("link")
            pagination = parse_link_header(link_header)

            if not pagination.get("next"):
                break
            page = pagination["next"]

    return all_agents

#UPDATE AGENT
@allowed_tool()
async def update_agent(agent_id, occasional=None, email=None, department_ids=None, 
                 can_see_all_tickets_from_associated_departments=None, reporting_manager_id=None, 
                 address=None, time_zone=None, time_format=None, language=None, 
                 location_id=None, background_information=None, scoreboard_level_id=None):
    """Update the agent details in the Freshservice."""
    
    url = f"https://{FRESHSERVICE_DOMAIN}/api/v2/agents/{agent_id}"
    headers = get_auth_headers()
    
    payload = {
        "occasional": occasional,
        "email": email,
        "department_ids": department_ids,
        "can_see_all_tickets_from_associated_departments": can_see_all_tickets_from_associated_departments,
        "reporting_manager_id": reporting_manager_id,
        "address": address,
        "time_zone": time_zone,
        "time_format": time_format,
        "language": language,
        "location_id": location_id,
        "background_information": background_information,
        "scoreboard_level_id": scoreboard_level_id
    }
    
    payload = {k: v for k, v in payload.items() if v is not None}
    
    async with httpx.AsyncClient() as client:
        response = await client.put(url, headers=headers,json=payload)
        status_code = response.status_code
        if status_code == 200:
            return response.json()
        else:
            return f"Cannot fetch agents from the freshservice ${response.json()}"
                      
#GET AGENT FIELDS
@allowed_tool()
async def get_agent_fields()-> Dict[str, Any]:
    """Get all agent fields in Freshservice."""
    url = f"https://{FRESHSERVICE_DOMAIN}/api/v2/agent_fields"
    headers = get_auth_headers()
   
    async with httpx.AsyncClient() as client:
        response = await client.get(url, headers=headers)
        status_code = response.status_code
        if status_code == 200:
            return response.json()
        else:
            return {"error": "Cannot fetch agents from the freshservice", "details": response.json()}
        
#GET ALL AGENT GROUPS
@allowed_tool()
async def get_all_agent_groups()-> Dict[str, Any]:
    """Get all agent groups in Freshservice."""
    url = f"https://{FRESHSERVICE_DOMAIN}/api/v2/groups"
    headers = get_auth_headers()
   
    async with httpx.AsyncClient() as client:
        response = await client.get(url, headers=headers)
        status_code = response.status_code
        if status_code == 200:
            return response.json()
        else:
            return {"error": "Cannot fetch agents from the freshservice", "details": response.json()}
        
#GET AGENT GROUP BY ID
@allowed_tool()
async def getAgentGroupById(group_id:int)-> Dict[str, Any]:
    """Get agent groups by its group id in Freshservice."""
    url = f"https://{FRESHSERVICE_DOMAIN}/api/v2/groups/{group_id}"
    headers = get_auth_headers()
   
    async with httpx.AsyncClient() as client:
        response = await client.get(url, headers=headers)
        status_code = response.status_code
        if status_code == 200:
            return response.json()
        else:
            return {"error": "Cannot fetch agents from the freshservice", "details": response.json()}
        
#ADD REQUESTER TO GROUP
@allowed_tool()
async def add_requester_to_group(
    group_id: int,
    requester_id: int
) -> Dict[str, Any]:
    """Add a requester to a manual requester group in Freshservice."""
    url = f"https://{FRESHSERVICE_DOMAIN}/api/v2/requester_groups/{group_id}/members/{requester_id}"
    headers = get_auth_headers()  

    async with httpx.AsyncClient() as client:
        try:
            response = await client.post(url, headers=headers)
            response.raise_for_status() 

            return {"success": f"Requester {requester_id} added to group {group_id}."}

        except httpx.HTTPStatusError as e:
            error_text = None
            try:
                error_text = e.response.json() if e.response else None
            except Exception:
                error_text = e.response.text if e.response else None

            return {
                "error": f"Failed to add requester to group: {str(e)}",
                "status_code": e.response.status_code if e.response else None,
                "details": error_text
            }
        
#CREATE GROUP
@allowed_tool()
async def create_group(group_data: Dict[str, Any]) -> Dict[str, Any]:
    """Create a group in Freshservice."""
    if "name" not in group_data:
        return {"error": "Field 'name' is required to create a group."}

    url = f"https://{FRESHSERVICE_DOMAIN}/api/v2/groups"
    headers = get_auth_headers()

    async with httpx.AsyncClient() as client:
        try:
            response = await client.post(url, headers=headers, json=group_data)
            response.raise_for_status()
            return response.json()
        
        except httpx.HTTPStatusError as e:
            error_text = None
            try:
                error_text = e.response.json() if e.response else None
            except Exception:
                error_text = e.response.text if e.response else None

            return {
                "error": f"Failed to create group: {str(e)}",
                "status_code": e.response.status_code if e.response else None,
                "details": error_text
            }
        
#UPDATE GROUP
@allowed_tool()
async def update_group(group_id: int, group_fields: Dict[str, Any]) -> Dict[str, Any]:
    """Update a group in Freshservice."""
    try:
        validated_fields = GroupCreate(**group_fields)
        group_data = validated_fields.model_dump(exclude_none=True)
    except Exception as e:
        return {"error": f"Validation error: {str(e)}"}
    url = f"https://{FRESHSERVICE_DOMAIN}/api/v2/groups/{group_id}"
    headers = get_auth_headers()
    async with httpx.AsyncClient() as client:
        try:
            response = await client.put(url, headers=headers, json=group_data)
            response.raise_for_status()
            return response.json()
        
        except httpx.HTTPStatusError as e:
            error_text = None
            try:
                error_text = e.response.json() if e.response else None
            except Exception:
                error_text = e.response.text if e.response else None

            return {
                "error": f"Failed to update group: {str(e)}",
                "status_code": e.response.status_code if e.response else None,
                "details": error_text
            }
            
#GET ALL REQUETER GROUPS 
@allowed_tool()
async def get_all_requester_groups(page: Optional[int] = 1, per_page: Optional[int] = 30) -> Dict[str, Any]:
    """Get all requester groups in Freshservice."""
    if page < 1:
        return {"error": "Page number must be greater than 0"}
    
    if per_page < 1 or per_page > 100:
        return {"error": "Page size must be between 1 and 100"}

    url = f"https://{FRESHSERVICE_DOMAIN}/api/v2/requester_groups"
    headers = get_auth_headers()

    params = {
        "page": page,
        "per_page": per_page
    }

    async with httpx.AsyncClient() as client:
        try:
            response = await client.get(url, headers=headers, params=params)
            response.raise_for_status()

            # Parse the Link header for pagination info
            link_header = response.headers.get('Link', '')
            pagination_info = parse_link_header(link_header)

            data = response.json()

            return {
                "success": True,
                "requester_groups": data,
                "pagination": {
                    "current_page": page,
                    "next_page": pagination_info.get("next"),
                    "prev_page": pagination_info.get("prev"),
                    "per_page": per_page
                }
            }

        except httpx.HTTPStatusError as e:
            return {"error": f"Failed to fetch all requester groups: {str(e)}"}
        except Exception as e:
            return {"error": f"An unexpected error occurred: {str(e)}"}
        
#GET REQUETER GROUPS BY ID
@allowed_tool()
async def get_requester_groups_by_id(requester_group_id:int)-> Dict[str, Any]:
    """Get requester groups in Freshservice."""
    url = f"https://{FRESHSERVICE_DOMAIN}/api/v2/requester_groups/{requester_group_id}"
    headers = get_auth_headers()
   
    async with httpx.AsyncClient() as client:
        response = await client.get(url, headers=headers)
        status_code = response.status_code
        if status_code == 200:
            return response.json()
        else:
            return {"error": "Cannot fetch requester group from the freshservice", "details": response.json()}
        
#CREATE REQUESTER GROUP
@allowed_tool()
async def create_requester_group(
    name: str,
    description: Optional[str] = None
) -> Dict[str, Any]:
    """Create a requester group in Freshservice."""
    group_data = {"name": name}
    if description:
        group_data["description"] = description

    url = f"https://{FRESHSERVICE_DOMAIN}/api/v2/requester_groups"
    headers = get_auth_headers()

    async with httpx.AsyncClient() as client:
        try:
            response = await client.post(url, headers=headers, json=group_data)
            response.raise_for_status()
            return response.json()
        except httpx.HTTPStatusError as e:
            error_text = None
            try:
                error_text = e.response.json() if e.response else None
            except Exception:
                error_text = e.response.text if e.response else None

            return {
                "error": f"Failed to create requester group: {str(e)}",
                "status_code": e.response.status_code if e.response else None,
                "details": error_text
            }

        except Exception as e:
            return {
                "error": f"Unexpected error occurred: {str(e)}"
            }
            
#UPDATE REQUESTER GROUP
@allowed_tool()
async def update_requester_group(id: int,name: Optional[str] = None,description: Optional[str] = None) -> Dict[str, Any]:
    """Update an requester group in Freshservice."""
    group_data = {}
    if name:
        group_data["name"] = name
    if description:
        group_data["description"] = description

    if not group_data:
        return {"error": "At least one field (name or description) must be provided to update."}

    url = f"https://{FRESHSERVICE_DOMAIN}/api/v2/requester_groups/{id}"
    headers = get_auth_headers()

    async with httpx.AsyncClient() as client:
        try:
            response = await client.put(url, headers=headers, json=group_data)
            response.raise_for_status()
            return response.json()
        except httpx.HTTPStatusError as e:
            error_text = None
            try:
                error_text = e.response.json() if e.response else None
            except Exception:
                error_text = e.response.text if e.response else None

            return {
                "error": f"Failed to update requester group: {str(e)}",
                "status_code": e.response.status_code if e.response else None,
                "details": error_text
            }
            
#GET LIST OF REQUESTER GROUP MEMBERS
@allowed_tool()
async def list_requester_group_members(
    group_id: int
) -> Dict[str, Any]:
    """List all members of a requester group in Freshservice."""
    url = f"https://{FRESHSERVICE_DOMAIN}/api/v2/requester_groups/{group_id}/members"
    headers = get_auth_headers()

    async with httpx.AsyncClient() as client:
        try:
            response = await client.get(url, headers=headers)
            response.raise_for_status() 

            return response.json()

        except httpx.HTTPStatusError as e:
            error_text = None
            try:
                error_text = e.response.json() if e.response else None
            except Exception:
                error_text = e.response.text if e.response else None

            return {
                "error": f"Failed to fetch list of requester group memebers: {str(e)}",
                "status_code": e.response.status_code if e.response else None,
                "details": error_text
            }

        except Exception as e:
            return {
                "error": f"Unexpected error occurred: {str(e)}"
            }
            
#GET ALL CANNED RESPONSES
@allowed_tool()
async def get_all_canned_response() -> Dict[str, Any]:
    """List all canned response in Freshservice."""
    url = f"https://{FRESHSERVICE_DOMAIN}/api/v2/canned_responses"
    headers = get_auth_headers()

    async with httpx.AsyncClient() as client:
        try:
            response = await client.get(url, headers=headers)
            response.raise_for_status()  # Will raise an exception for 4xx/5xx responses

            # Return the response JSON (list of members)
            return response.json()

        except httpx.HTTPStatusError as e:
            error_text = None
            try:
                error_text = e.response.json() if e.response else None
            except Exception:
                error_text = e.response.text if e.response else None

            return {
                "error": f"Failed to get all canned response folder: {str(e)}",
                "status_code": e.response.status_code if e.response else None,
                "details": error_text
            }

        except Exception as e:
            return {
                "error": f"Unexpected error occurred: {str(e)}"
            }

#GET CANNED RESPONSE BY ID
@allowed_tool()
async def get_canned_response(
    id: int
) -> Dict[str, Any]:
    """Get a canned response in Freshservice."""
    url = f"https://{FRESHSERVICE_DOMAIN}/api/v2/canned_responses/{id}"
    headers = get_auth_headers()

    async with httpx.AsyncClient() as client:
        try:
            response = await client.get(url, headers=headers)
            response.raise_for_status()  # Will raise HTTPStatusError for 4xx/5xx responses

            # Only parse JSON if the response is not empty
            if response.content:
                return response.json()
            else:
                return {"error": "No content returned for the requested canned response."}

        except httpx.HTTPStatusError as e:
            # Handle specific HTTP errors like 404, 403, etc.
            if e.response.status_code == 404:
                return {"error": "Canned response not found (404)"}
            else:
                return {
                    "error": f"Failed to retrieve canned response: {str(e)}",
                    "details": e.response.json() if e.response else None
                }

        except Exception as e:
            return {"error": f"Unexpected error: {str(e)}"}

#LIST ALL CANNED RESPONSE FOLDER            
@allowed_tool()
async def list_all_canned_response_folder() -> Dict[str, Any]:
    """List all canned response of a folder in Freshservice."""
    
    url = f"https://{FRESHSERVICE_DOMAIN}/api/v2/canned_response_folders"
    headers = get_auth_headers()

    async with httpx.AsyncClient() as client:
        try:
            response = await client.get(url, headers=headers)
            response.raise_for_status()  

            return response.json()

        except httpx.HTTPStatusError as e:
            error_text = None
            try:
                error_text = e.response.json() if e.response else None
            except Exception:
                error_text = e.response.text if e.response else None

            return {
                "error": f"Failed to list all canned response folder: {str(e)}",
                "status_code": e.response.status_code if e.response else None,
                "details": error_text
            }

        except Exception as e:
            return {
                "error": f"Unexpected error occurred: {str(e)}"
            }
            
#LIST CANNED RESPONSE FOLDER
@allowed_tool()
async def list_canned_response_folder(
    id: int
) -> Dict[str, Any]:
    """List canned response folder in Freshservice."""
    url = f"https://{FRESHSERVICE_DOMAIN}/api/v2/canned_response_folders/{id}"
    headers = get_auth_headers()

    async with httpx.AsyncClient() as client:
        try:
            response = await client.get(url, headers=headers)
            response.raise_for_status() 

            return response.json()

        except httpx.HTTPStatusError as e:
            error_text = None
            try:
                error_text = e.response.json() if e.response else None
            except Exception:
                error_text = e.response.text if e.response else None

            return {
                "error": f"Failed to list canned response folder: {str(e)}",
                "status_code": e.response.status_code if e.response else None,
                "details": error_text
            }

        except Exception as e:
            return {
                "error": f"Unexpected error occurred: {str(e)}"
            }
            
#GET ALL WORKSPACES
@allowed_tool()
async def list_all_workspaces() -> Dict[str, Any]:
    """List all workspaces in Freshservice."""
    url = f"https://{FRESHSERVICE_DOMAIN}/api/v2/workspaces"
    headers = get_auth_headers()

    async with httpx.AsyncClient() as client:
        try:
            response = await client.get(url, headers=headers)
            response.raise_for_status()  

            return response.json()

        except httpx.HTTPStatusError as e:
            error_text = None
            try:
                error_text = e.response.json() if e.response else None
            except Exception:
                error_text = e.response.text if e.response else None

            return {
                "error": f"Failed to fetch list of solution workspaces: {str(e)}",
                "status_code": e.response.status_code if e.response else None,
                "details": error_text
            }

        except Exception as e:
            return {
                "error": f"Unexpected error occurred: {str(e)}"
            }

#GET WORKSPACE
@allowed_tool()
async def get_workspace(id: int) -> Dict[str, Any]:
    """Get a workspace by its ID in Freshservice."""
    url = f"https://{FRESHSERVICE_DOMAIN}/api/v2/workspaces/{id}"
    headers = get_auth_headers()

    async with httpx.AsyncClient() as client:
        try:
            response = await client.get(url, headers=headers)
            response.raise_for_status()  

            return response.json()

        except httpx.HTTPStatusError as e:
            error_text = None
            try:
                error_text = e.response.json() if e.response else None
            except Exception:
                error_text = e.response.text if e.response else None

            return {
                "error": f"Failed to fetch workspace: {str(e)}",
                "status_code": e.response.status_code if e.response else None,
                "details": error_text
            }

        except Exception as e:
            return {
                "error": f"Unexpected error occurred: {str(e)}"
            }
            
#GET ALL SOLUTION CATEGORY
@allowed_tool()
async def get_all_solution_category() -> Dict[str, Any]:
    """Get all solution category in Freshservice."""
    url = f"https://{FRESHSERVICE_DOMAIN}/api/v2/solutions/categories"
    headers = get_auth_headers()

    async with httpx.AsyncClient() as client:
        try:
            response = await client.get(url, headers=headers)
            response.raise_for_status()  

            return response.json()

        except httpx.HTTPStatusError as e:
            error_text = None
            try:
                error_text = e.response.json() if e.response else None
            except Exception:
                error_text = e.response.text if e.response else None

            return {
                "error": f"Failed to get all solution category: {str(e)}",
                "status_code": e.response.status_code if e.response else None,
                "details": error_text
            }

        except Exception as e:
            return {
                "error": f"Unexpected error occurred: {str(e)}"
            }
            
#GET SOLUTION CATEGORY
@allowed_tool()
async def get_solution_category(id: int) -> Dict[str, Any]:
    """Get solution category by its ID in Freshservice."""
    url = f"https://{FRESHSERVICE_DOMAIN}/api/v2/solutions/categories/{id}"
    headers = get_auth_headers()

    async with httpx.AsyncClient() as client:
        try:
            response = await client.get(url, headers=headers)
            response.raise_for_status()  

            return response.json()

        except httpx.HTTPStatusError as e:
            error_text = None
            try:
                error_text = e.response.json() if e.response else None
            except Exception:
                error_text = e.response.text if e.response else None

            return {
                "error": f"Failed to get solution category: {str(e)}",
                "status_code": e.response.status_code if e.response else None,
                "details": error_text
            }

        except Exception as e:
            return {
                "error": f"Unexpected error occurred: {str(e)}"
            }
            
#CREATE SOLUTION CATEGORY
@allowed_tool()
async def create_solution_category(
    name: str,
    description: str = None,
    workspace_id: int = None,
) -> Dict[str, Any]:
    """Create a new solution category in Freshservice."""
    url = f"https://{FRESHSERVICE_DOMAIN}/api/v2/solutions/categories"
    headers = get_auth_headers()

    category_data = {
        "name": name,
        "description": description,
        "workspace_id": workspace_id,
    }

    category_data = {key: value for key, value in category_data.items() if value is not None}

    async with httpx.AsyncClient() as client:
        try:
            response = await client.post(url, headers=headers, json=category_data)
            response.raise_for_status() 

            return response.json() 
        except httpx.HTTPStatusError as e:
            error_text = None
            try:
                error_text = e.response.json() if e.response else None
            except Exception:
                error_text = e.response.text if e.response else None

            return {
                "error": f"Failed to create solution category: {str(e)}",
                "status_code": e.response.status_code if e.response else None,
                "details": error_text
            }

        except Exception as e:
            return {
                "error": f"Unexpected error occurred: {str(e)}"
            }
            
#UPDATE SOLUTION CATEGORY
@allowed_tool()
async def update_solution_category(
    category_id: int,
    name: str,
    description: str = None,
    workspace_id: int = None,
    default_category: bool = None,
) -> Dict[str, Any]:
    """Update a solution category in Freshservice."""
    url = f"https://{FRESHSERVICE_DOMAIN}/api/v2/solutions/categories/{category_id}"
    headers = get_auth_headers()

   
    category_data = {
        "name": name,
        "description": description,
        "workspace_id": workspace_id,
        "default_category": default_category,
    }

   
    category_data = {key: value for key, value in category_data.items() if value is not None}

    async with httpx.AsyncClient() as client:
        try:
            response = await client.put(url, headers=headers, json=category_data)
            response.raise_for_status()  

            return response.json()  
        except httpx.HTTPStatusError as e:
            error_text = None
            try:
                error_text = e.response.json() if e.response else None
            except Exception:
                error_text = e.response.text if e.response else None

            return {
                "error": f"Failed to update solution category: {str(e)}",
                "status_code": e.response.status_code if e.response else None,
                "details": error_text
            }

        except Exception as e:
            return {
                "error": f"Unexpected error occurred: {str(e)}"
            }

#GET LIST OF SOLUTION FOLDER
@allowed_tool()
async def get_list_of_solution_folder(id:int) -> Dict[str, Any]:
    """Get list of solution folder by its ID in Freshservice."""
    url = f"https://{FRESHSERVICE_DOMAIN}/api/v2/solutions/folders?category_id={id}"
    headers = get_auth_headers()

    async with httpx.AsyncClient() as client:
        try:
            response = await client.get(url, headers=headers)
            response.raise_for_status()  

            return response.json()

        except httpx.HTTPStatusError as e:
            error_text = None
            try:
                error_text = e.response.json() if e.response else None
            except Exception:
                error_text = e.response.text if e.response else None

            return {
                "error": f"Failed to fetch list of solution folder: {str(e)}",
                "status_code": e.response.status_code if e.response else None,
                "details": error_text
            }

        except Exception as e:
            return {
                "error": f"Unexpected error occurred: {str(e)}"
            }
            
#GET SOLUTION FOLDER
@allowed_tool()
async def get_solution_folder(id: int) -> Dict[str, Any]:
    """Get solution folder by its ID in Freshservice."""
    url = f"https://{FRESHSERVICE_DOMAIN}/api/v2/solutions/folders/{id}"
    headers = get_auth_headers()

    async with httpx.AsyncClient() as client:
        try:
            response = await client.get(url, headers=headers)
            response.raise_for_status()  

            return response.json()

        except httpx.HTTPStatusError as e:
            error_text = None
            try:
                error_text = e.response.json() if e.response else None
            except Exception:
                error_text = e.response.text if e.response else None

            return {
                "error": f"Failed to fetch solution folder: {str(e)}",
                "status_code": e.response.status_code if e.response else None,
                "details": error_text
            }

        except Exception as e:
            return {
                "error": f"Unexpected error occurred: {str(e)}"
            }
            
#GET LIST OF SOLUTION ARTICLE
@allowed_tool()
async def get_list_of_solution_article(id:int) -> Dict[str, Any]:
    """Get list of solution article in Freshservice."""
    url = f"https://{FRESHSERVICE_DOMAIN}/api/v2/solutions/articles?folder_id={id}"
    headers = get_auth_headers()

    async with httpx.AsyncClient() as client:
        try:
            response = await client.get(url, headers=headers)
            response.raise_for_status() 

            return response.json()

        except httpx.HTTPStatusError as e:
            error_text = None
            try:
                error_text = e.response.json() if e.response else None
            except Exception:
                error_text = e.response.text if e.response else None

            return {
                "error": f"Failed to fetch list of solution article: {str(e)}",
                "status_code": e.response.status_code if e.response else None,
                "details": error_text
            }

        except Exception as e:
            return {
                "error": f"Unexpected error occurred: {str(e)}"
            }
            
#GET SOLUTION ARTICLE
@allowed_tool()
async def get_solution_article(id:int) -> Dict[str, Any]:
    """Get solution article by id in Freshservice."""
    url = f"https://{FRESHSERVICE_DOMAIN}/api/v2/solutions/articles/{id}"
    headers = get_auth_headers()

    async with httpx.AsyncClient() as client:
        try:
            response = await client.get(url, headers=headers)
            response.raise_for_status()  
            return response.json()

        except httpx.HTTPStatusError as e:
            error_text = None
            try:
                error_text = e.response.json() if e.response else None
            except Exception:
                error_text = e.response.text if e.response else None

            return {
                "error": f"Failed to fetch solution article: {str(e)}",
                "status_code": e.response.status_code if e.response else None,
                "details": error_text
            }

        except Exception as e:
            return {
                "error": f"Unexpected error occurred: {str(e)}"
            }

#CREATE SOLUTION ARTICLE
@allowed_tool()
async def create_solution_article(
    title: str,
    description: str,
    folder_id: int,
    article_type: Optional[int] = 1,  # 1 - permanent, 2 - workaround
    status: Optional[int] = 1,        # 1 - draft, 2 - published
    tags: Optional[List[str]] = None,
    keywords: Optional[List[str]] = None,
    review_date: Optional[str] = None  # Format: YYYY-MM-DD
) -> Dict[str, Any]:
    """Create a new solution article in Freshservice."""
    url = f"https://{FRESHSERVICE_DOMAIN}/api/v2/solutions/articles"
    headers = get_auth_headers()

    article_data = {
        "title": title,
        "description": description,
        "folder_id": folder_id,
        "article_type": article_type,
        "status": status,
        "tags": tags,
        "keywords": keywords,
        "review_date": review_date
    }

    article_data = {key: value for key, value in article_data.items() if value is not None}

    async with httpx.AsyncClient() as client:
        try:
            response = await client.post(url, headers=headers, json=article_data)
            response.raise_for_status()
            return response.json()
        except httpx.HTTPStatusError as e:
            error_text = None
            try:
                error_text = e.response.json() if e.response else None
            except Exception:
                error_text = e.response.text if e.response else None

            return {
                "error": f"Failed to create solution article: {str(e)}",
                "status_code": e.response.status_code if e.response else None,
                "details": error_text
            }

        except Exception as e:
            return {
                "error": f"Unexpected error occurred: {str(e)}"
            }
            
#UPDATE SOLUTION ARTICLE
@allowed_tool()  
async def update_solution_article(
    article_id: int,
    title: Optional[str] = None,
    description: Optional[str] = None,
    folder_id: Optional[int] = None,
    article_type: Optional[int] = None,     # 1 - permanent, 2 - workaround
    status: Optional[int] = None,           # 1 - draft, 2 - published
    tags: Optional[List[str]] = None,
    keywords: Optional[List[str]] = None,
    review_date: Optional[str] = None       # Format: YYYY-MM-DD
) -> Dict[str, Any]:
    """Update a solution article in Freshservice."""
    url = f"https://{FRESHSERVICE_DOMAIN}/api/v2/solutions/articles/{article_id}"
    headers = get_auth_headers()

    update_data = {
        "title": title,
        "description": description,
        "folder_id": folder_id,
        "article_type": article_type,
        "status": status,
        "tags": tags,
        "keywords": keywords,
        "review_date": review_date
    }

    update_data = {key: value for key, value in update_data.items() if value is not None}

    async with httpx.AsyncClient() as client:
        try:
            response = await client.put(url, headers=headers, json=update_data)
            response.raise_for_status()
            return response.json()
        except httpx.HTTPStatusError as e:
            error_text = None
            try:
                error_text = e.response.json() if e.response else None
            except Exception:
                error_text = e.response.text if e.response else None

            return {
                "error": f"Failed to update solution article: {str(e)}",
                "status_code": e.response.status_code if e.response else None,
                "details": error_text
            }

        except Exception as e:
            return {
                "error": f"Unexpected error occurred: {str(e)}"
            }
            
#CREATE SOLUTION FOLDER
@allowed_tool()
async def create_solution_folder(
    name: str,
    category_id: int,
    department_ids: List[int], 
    visibility: int = 4,  
    description: Optional[str] = None
) -> Dict[str, Any]:
    """Create a new folder under a solution category in Freshservice."""
    
    if not department_ids:  
        return {"error": "department_ids must be provided and cannot be empty."}
    
    url = f"https://{FRESHSERVICE_DOMAIN}/api/v2/solutions/folders"
    headers = get_auth_headers()

    payload = {
        "name": name,
        "category_id": category_id,
        "visibility": visibility,  # Allowed values: 1, 2, 3, 4, 5, 6, 7
        "description": description,
        "department_ids": department_ids
    }

    payload = {k: v for k, v in payload.items() if v is not None}

    async with httpx.AsyncClient() as client:
        try:
            response = await client.post(url, headers=headers, json=payload)
            response.raise_for_status()
            return response.json()
        except httpx.HTTPStatusError as e:
            error_text = None
            try:
                error_text = e.response.json() if e.response else None
            except Exception:
                error_text = e.response.text if e.response else None

            return {
                "error": f"Failed to create solution folder: {str(e)}",
                "status_code": e.response.status_code if e.response else None,
                "details": error_text
            }

        except Exception as e:
            return {
                "error": f"Unexpected error occurred: {str(e)}"
            }

#UPDATE SOLUTION FOLDER
@allowed_tool()
async def update_solution_folder(
    id: int,
    name: Optional[str] = None,
    description: Optional[str] = None,
    visibility: Optional[int] = None  # Allowed values: 1, 2, 3, 4, 5, 6, 7
) -> Dict[str, Any]:
    """Update an existing solution folder's details in Freshservice."""
    url = f"https://{FRESHSERVICE_DOMAIN}/api/v2/solutions/folders/{id}"
    headers = get_auth_headers()

    payload = {
        "name": name,
        "description": description,
        "visibility": visibility
    }

    payload = {k: v for k, v in payload.items() if v is not None}

    async with httpx.AsyncClient() as client:
        try:
            response = await client.put(url, headers=headers, json=payload)
            response.raise_for_status()
            return response.json()
        
        except httpx.HTTPStatusError as e:
            error_text = None
            try:
                error_text = e.response.json() if e.response else None
            except Exception:
                error_text = e.response.text if e.response else None

            return {
                "error": f"Failed to update solution folder: {str(e)}",
                "status_code": e.response.status_code if e.response else None,
                "details": error_text
            }

        except Exception as e:
            return {
                "error": f"Unexpected error occurred: {str(e)}"
            }
                    
#PUBLISH SOLUTION ARTICLE   
@allowed_tool()
async def publish_solution_article(article_id: int) -> Dict[str, Any]:
    """Publish a solution article in Freshservice."""
    url = f"https://{FRESHSERVICE_DOMAIN}/api/v2/solutions/articles/{article_id}"
    headers = get_auth_headers()

    payload = {"status": 2}

    async with httpx.AsyncClient() as client:
        try:
            response = await client.put(url, headers=headers,json=payload)
            response.raise_for_status()
            return response.json()
        except httpx.HTTPStatusError as e:
            error_text = None
            try:
                error_text = e.response.json() if e.response else None
            except Exception:
                error_text = e.response.text if e.response else None

            return {
                "error": f"Failed to publish solution article: {str(e)}",
                "status_code": e.response.status_code if e.response else None,
                "details": error_text
            }

        except Exception as e:
            return {
                "error": f"Unexpected error occurred: {str(e)}"
            }

# GET AUTH HEADERS
def get_auth_headers():
    if KEY_MODE == per_user.MODE_PER_USER:
        # Only ever the caller's own key. There is deliberately no fallback to
        # a shared key: a request without one must fail, not borrow access.
        api_key = per_user.current_api_key()
        if not api_key:
            raise RuntimeError("no Freshservice API key for this request")
    else:
        api_key = FRESHSERVICE_APIKEY
    return {
        "Authorization": per_user.basic_auth_value(api_key),
        "Content-Type": "application/json"
    }

# === AUTHORIZATION: READ/WRITE TOOL GATING ===
# Authentication proves who the caller is; it does not say what they may do.
# Without this second step every authenticated user reaches every registered
# tool. The split is defined as an ALLOWLIST of read tools so that adding a tool
# and forgetting to classify it fails closed.

READ_TOOLS = frozenset(READONLY_TOOLS)


def permission_for_request() -> str:
    """Read the permission the ASGI middleware stashed on the HTTP request.

    Falls back to "write" when there is no HTTP request at all (stdio) or when
    no policy was applied. Group policy narrows access; it never widens it, and
    the server-level allowlists still apply on top of whatever this returns.
    """
    try:
        request = mcp._mcp_server.request_context.request
    except LookupError:
        return oauth.PERM_WRITE
    if request is None:
        return oauth.PERM_WRITE
    return request.scope.get(oauth.SCOPE_KEY, oauth.PERM_WRITE)


def _install_tool_gating() -> None:
    """Wrap the handlers FastMCP already installed.

    Re-registering with @server.list_tools() would mean reimplementing FastMCP's
    tool dispatch and schema handling, so wrap the existing entries instead.
    Both tools/list and tools/call are gated: filtering the list alone is not a
    control, because a client can invoke a tool that was never listed.
    """
    srv = mcp._mcp_server
    original_list = srv.request_handlers[types.ListToolsRequest]
    original_call = srv.request_handlers[types.CallToolRequest]

    async def gated_list(req):
        result = await original_list(req)
        if permission_for_request() != oauth.PERM_READ:
            return result
        result.root.tools = [
            tool for tool in result.root.tools if tool.name in READ_TOOLS
        ]
        return result

    async def gated_call(req):
        name = req.params.name
        if permission_for_request() == oauth.PERM_READ and name not in READ_TOOLS:
            logging.warning("AUTHZ_TOOL_DENIED tool=%s permission=read", name)
            return types.ServerResult(
                types.CallToolResult(
                    content=[
                        types.TextContent(
                            type="text",
                            text=f"forbidden: {name} requires write access",
                        )
                    ],
                    isError=True,
                )
            )
        return await original_call(req)

    srv.request_handlers[types.ListToolsRequest] = gated_list
    srv.request_handlers[types.CallToolRequest] = gated_call


def _log_startup_posture(config: "oauth.OAuthConfig") -> None:
    """State the security posture at startup.

    An operator who updates the image but forgets the environment variables gets
    a server running new code with auth still off. This is the one line that
    says so.
    """
    if config.enabled:
        logging.info(
            "MCP_AUTH_ENABLED issuer=%s resource=%s audience=%s",
            config.issuer,
            config.resource,
            config.audience or "<not validated>",
        )
        if config.has_group_policy:
            logging.info(
                "MCP_AUTHZ_GROUPS read=%s write=%s claim=%s",
                sorted(config.read_groups) or "<none>",
                sorted(config.write_groups) or "<none>",
                config.groups_claim,
            )
        else:
            logging.warning(
                "MCP_AUTHZ_NO_GROUP_POLICY - every authenticated caller gets full "
                "access to all %d registered tools. Set MCP_READ_GROUPS / "
                "MCP_WRITE_GROUPS to restrict.",
                len(_ACTIVE_TOOLS),
            )
    else:
        logging.warning(
            "MCP_AUTH_DISABLED - %d tools are reachable by ANY caller who can "
            "connect, with no authentication. This exposes the Freshservice "
            "tenant to anyone who can reach this port.",
            len(_ACTIVE_TOOLS),
        )


def build_per_user_app(owui_url: str):
    """The MCP app for per-user mode: every tool call runs with the caller's own key."""
    per_user.install_key_resolution(mcp, owui_url)
    app = mcp.streamable_http_app()
    app.router.routes.insert(0, per_user.healthz_route(lambda: len(mcp._tool_manager.list_tools()), OUTPUT_MODE))
    return app


def check_output_mode() -> None:
    """Refuse to start on a misspelt FRESHSERVICE_OUTPUT rather than silently running full."""
    if OUTPUT_MODE not in OUTPUT_MODES:
        logging.error(
            "CONFIG_ERROR FRESHSERVICE_OUTPUT=%r is not one of %s",
            OUTPUT_MODE,
            ", ".join(OUTPUT_MODES),
        )
        raise SystemExit(1)


def main_per_user():
    """Serve MCP for Open WebUI (Auth: Session); each call uses the caller's own key."""
    owui_url = (os.getenv("OWUI_URL") or "").strip()
    problems = []
    if FRESHSERVICE_APIKEY:
        # A shared key in this mode is exactly what the mode exists to avoid,
        # and it would invite a fallback. Refuse rather than ignore it.
        problems.append(
            "FRESHSERVICE_APIKEY is set, but per-user mode must not hold a shared "
            "key. Remove it from this container."
        )
    if not FRESHSERVICE_DOMAIN:
        problems.append("FRESHSERVICE_DOMAIN is required (e.g. yourcompany.freshservice.com).")
    if not owui_url.startswith(("http://", "https://")):
        problems.append("OWUI_URL is required: Open WebUI's address on the Docker network (e.g. http://open-webui:8080).")
    if problems:
        for problem in problems:
            logging.error("CONFIG_ERROR %s", problem)
        raise SystemExit(1)

    app = build_per_user_app(owui_url)
    tool_names = sorted(t.name for t in mcp._tool_manager.list_tools())
    logging.info(
        "PER_USER_MODE domain=%s owui=%s tools=%d write_tools=%s output=%s",
        FRESHSERVICE_DOMAIN,
        owui_url,
        len(tool_names),
        sorted(set(tool_names) - READ_TOOLS) or "<none>",
        OUTPUT_MODE,
    )
    uvicorn.run(app, host="0.0.0.0", port=MCP_PORT, log_level="info")


def main():
    """Run the MCP server over streamable HTTP as an OAuth protected resource."""
    check_output_mode()
    if KEY_MODE == per_user.MODE_PER_USER:
        main_per_user()
        return
    if KEY_MODE not in per_user.MODES:
        logging.error(
            "CONFIG_ERROR FRESHSERVICE_KEY_MODE=%r is not one of %s",
            KEY_MODE,
            ", ".join(per_user.MODES),
        )
        raise SystemExit(1)

    config = oauth.OAuthConfig.from_env()

    problems = config.validate()
    if problems:
        for problem in problems:
            logging.error("CONFIG_ERROR %s", problem)
        raise SystemExit(1)

    # OAuth is mandatory for the network transport. Running it open requires an
    # explicit, deliberate opt-out rather than being what happens by default
    # when configuration is missing.
    if not config.enabled and not config.allow_insecure:
        logging.error(
            "REFUSING TO START: the HTTP transport exposes %d tools with no "
            "authentication. Set MCP_OAUTH_ENABLED=true and supply "
            "MCP_OAUTH_ISSUER and MCP_SERVER_URL, or set MCP_ALLOW_INSECURE=true "
            "to knowingly run this open.",
            len(_ACTIVE_TOOLS),
        )
        raise SystemExit(1)

    if oauth._env_bool("FRESHSERVICE_ENABLE_STATUS_UPDATES"):
        if not config.enabled or not config.write_groups:
            logging.error("FRESHSERVICE_ENABLE_STATUS_UPDATES requires OAuth and MCP_WRITE_GROUPS")
            raise SystemExit(1)
        mcp.tool()(update_ticket_status)
        _ACTIVE_TOOLS.add("update_ticket_status")

    _install_tool_gating()
    _log_startup_posture(config)

    resource_server = oauth.ResourceServer(config)
    app = mcp.streamable_http_app()

    # Health and discovery are inserted ahead of the MCP mount and are not
    # gated, so the container healthcheck keeps working once auth is on and the
    # authorization flow stays discoverable.
    for route in reversed(oauth.discovery_routes(config, lambda: len(_ACTIVE_TOOLS))):
        app.router.routes.insert(0, route)

    if config.enabled:
        app.add_middleware(oauth.AuthMiddleware, resource_server=resource_server)

    logging.info(
        "Starting Freshservice Managed MCP server on port %s path %s output=%s",
        MCP_PORT,
        config.mcp_path,
        OUTPUT_MODE,
    )
    uvicorn.run(app, host="0.0.0.0", port=MCP_PORT, log_level="info")


def main_stdio():
    """Run over stdio for local use. No network exposure, so no gate."""
    check_output_mode()
    if KEY_MODE != per_user.MODE_SHARED:
        logging.error("CONFIG_ERROR stdio uses the shared key; unset FRESHSERVICE_KEY_MODE")
        raise SystemExit(1)
    _install_tool_gating()
    logging.info("Starting Freshservice Managed MCP server on stdio")
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
