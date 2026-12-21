"""
TESHQ Subscribe Command
Allows users to subscribe to updates and announcements via CLI.
"""

from typing import Optional

import typer
from pydantic import ValidationError

from teshq.config.loader import save_config
from teshq.subscriptions.client import SubscriberClient, SubscriptionRequest, SubscriptionStatus
from teshq.utils.ui import confirm, error, handle_error, info, print_header, print_markdown, prompt, space
from teshq.utils.ui import status as ui_status
from teshq.utils.ui import success, tip, warning

try:
    from importlib.metadata import PackageNotFoundError, version

    try:
        __version__ = version("teshq")
    except PackageNotFoundError:
        __version__ = "1.0.0"
except ImportError:
    __version__ = "1.0.0"


app = typer.Typer(
    name="subscribe",
    help="Subscribe to TESHQ updates and announcements.",
    invoke_without_command=True,
)


def display_welcome():
    """Display welcome message and benefits"""
    space()
    print_header("Subscribe to TESHQ Updates", "Stay informed about new features and improvements")
    space()

    benefits = """
By subscribing, you'll receive:

✨ **New feature announcements**
🐛 **Important bug fixes and updates**
📚 **Tips and best practices**
🚀 **Early access to beta features**

We respect your privacy and will never spam you or share your email.
You can unsubscribe at any time.
    """

    print_markdown(benefits)
    space()


PANEL_DETAILS = "✨ Subscriber Details"
PANEL_AUTOMATION = "⚙️ Automation & Scripting"


def get_validated_name() -> str:
    """Get and validate user name"""
    while True:
        try:
            name = prompt("Enter your name")
            if name and len(name.strip()) >= 2:
                return name.strip()
            warning("Name must be at least 2 characters long")
        except (KeyboardInterrupt, typer.Abort):
            raise KeyboardInterrupt


def get_validated_email() -> str:
    """Get and validate email with Pydantic"""
    while True:
        try:
            email = prompt("Enter your email")
            try:
                SubscriptionRequest(name="Valid Name", email=email, cli_version=__version__)
                return email.strip().lower()
            except ValidationError as e:
                errors = e.errors()
                email_errors = [err for err in errors if "email" in str(err.get("loc", []))]
                if email_errors:
                    warning(f"{email_errors[0]['msg']}")
                else:
                    warning("Please enter a valid email address")
        except (KeyboardInterrupt, typer.Abort):
            raise KeyboardInterrupt


def display_confirmation(name: str, email: str) -> bool:
    """Display confirmation dialog"""
    space()
    info(f"Name:  {name}")
    info(f"Email: {email}")
    info(f"CLI Version: {__version__}")
    space()
    return confirm("Proceed with subscription?", default=True)


def _persist_subscriber_metadata(email: str, subscriber_id: Optional[str]) -> None:
    """Save subscriber email and optional ID locally."""
    save_data = {"SUBSCRIBER_EMAIL": email}
    if subscriber_id:
        info(f"Subscriber ID: {subscriber_id}", dim=True)
        save_data["SUBSCRIBER_ID"] = subscriber_id
    save_config(save_data)


def _handle_disposable_email(result, email: str) -> int:
    error(result.message)
    space()
    warning("Please use a permanent email address such as:")
    info("  • Gmail, Outlook, Yahoo", indent=1)
    info("  • Your work or school email", indent=1)
    info("  • Your personal domain", indent=1)
    return 1


def _handle_invalid_subscription_input(result, email: str) -> int:
    error(result.message)
    if result.details:
        space()
        warning("Validation Details:")
        for key, value in result.details.items():
            info(f"  • {key}: {value}", indent=1)
    return 1


def handle_subscription_result(result, email: str) -> int:
    """Handle and display subscription result."""
    space()
    if result.status in (SubscriptionStatus.SUCCESS, SubscriptionStatus.RESUBSCRIBED):
        msg = (
            "🎉 Subscription successful! Welcome to TESHQ."
            if result.status == SubscriptionStatus.SUCCESS
            else "🎉 Welcome back! You have been re-subscribed."
        )
        success(msg)
        _persist_subscriber_metadata(email, result.subscriber_id)
        if result.status == SubscriptionStatus.SUCCESS:
            space()
            tip("Check your email for a confirmation message")
        return 0
    if result.status == SubscriptionStatus.ALREADY_SUBSCRIBED:
        info("You are already subscribed. Thank you!")
        if result.subscriber_id:
            info(f"Subscriber ID: {result.subscriber_id}", dim=True)
        return 0
    if result.status == SubscriptionStatus.DISPOSABLE_EMAIL:
        return _handle_disposable_email(result, email)
    if result.status == SubscriptionStatus.INVALID_INPUT:
        return _handle_invalid_subscription_input(result, email)

    _error_tips = {
        SubscriptionStatus.RATE_LIMITED: ("warn", f"⏳ {result.message}", "Please try again later"),
        SubscriptionStatus.SERVICE_UNAVAILABLE: ("err", f"🔧 {result.message}", "Please try again later"),
        SubscriptionStatus.PERMANENTLY_DELETED: (
            "err_dim",
            f"🚫 {result.message}",
            "This email address cannot be used for subscriptions.",
        ),
        SubscriptionStatus.CLIENT_ERROR: (
            "err",
            f"🌐 {result.message}",
            "Check your internet connection and try again",
        ),
    }
    kind, heading, footer_hint = _error_tips.get(
        result.status,
        (
            "err",
            result.message,
            "If this issue persists, please report it at:\nhttps://github.com/theshashank1/TESH-Query/issues",
        ),
    )
    if kind == "warn":
        warning(heading)
        space()
        info("This is a temporary rate limit to prevent abuse.", dim=True)
        tip(footer_hint)
    elif kind == "err_dim":
        error(heading)
        space()
        info(footer_hint, dim=True)
    else:
        error(heading)
        space()
        tip(footer_hint)
    return 1


@app.callback(invoke_without_command=True)
def subscribe(
    ctx: typer.Context,
    name: Optional[str] = typer.Option(
        None,
        "--name",
        "-n",
        help="Your full name (2-100 characters).",
        rich_help_panel=PANEL_DETAILS,
    ),
    email: Optional[str] = typer.Option(
        None,
        "--email",
        "-e",
        help="Your email address for release notifications.",
        rich_help_panel=PANEL_DETAILS,
    ),
    yes: bool = typer.Option(
        False,
        "--yes",
        "-y",
        help="Skip confirmation prompts (script-friendly).",
        rich_help_panel=PANEL_AUTOMATION,
    ),
):
    """
    Subscribe to TESHQ updates and announcements.

    Examples:

        # Interactive mode (recommended)
        $ teshq subscribe

        # Non-interactive mode
        $ teshq subscribe --name "Shashank Kumar" --email "shashank@example.com" -y
    """
    if ctx.invoked_subcommand is not None:
        return

    exit_code = 1
    try:
        if not (name and email):
            display_welcome()

        if not name:
            name = get_validated_name()

        if not email:
            email = get_validated_email()

        if not yes:
            if not display_confirmation(name, email):
                raise typer.Abort()

        space()
        with ui_status("Submitting subscription", "Subscription submitted"):
            with SubscriberClient(cli_version=__version__) as client:
                result = client.subscribe(name=name, email=email)

        exit_code = handle_subscription_result(result, email)

    except (typer.Abort, KeyboardInterrupt):
        space()
        info("Subscription cancelled.")
        exit_code = 0
    except Exception as e:
        space()
        handle_error(e, "Subscription", suggest_action="Check your internet connection and try again")
        exit_code = 1
    finally:
        space()
        raise typer.Exit(code=exit_code)


if __name__ == "__main__":
    app()
