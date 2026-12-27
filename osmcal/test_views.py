from datetime import UTC, datetime

import pytz
from django.contrib.auth import get_user_model
from django.forms import formset_factory
from django.test import Client, TestCase
from django.utils import timezone

from osmcal import forms
from osmcal.models import Event

User = get_user_model()


def event_form_data(**overrides):
    # Defaults every EventForm/QuestionFormSet field to "", so adding a
    # field to either form doesn't silently break callers.
    data = {name: "" for name in forms.EventForm().fields}

    management_form = formset_factory(forms.QuestionForm, extra=0)(prefix="questions").management_form
    data.update({management_form.add_prefix(k): v for k, v in management_form.initial.items()})

    data.update(overrides)
    return data


class AuthenticatedTestCase(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="testuser", password="testpass")
        self.client = Client()
        self.client.login(username="testuser", password="testpass")


class DuplicateEventTest(AuthenticatedTestCase):
    def test_duplicate_preserves_timezone(self):
        tz = "Europe/Berlin"
        original = Event.objects.create(
            name="Berlin Meetup",
            start=pytz.timezone(tz).localize(datetime(2027, 6, 15, 18, 0)),
            kind="MEET",
            timezone=tz,
        )

        resp = self.client.post(
            f"/event/{original.id}/duplicate/",
            event_form_data(
                name=original.name,
                start="2027-09-20 18:00:00",
                kind=original.kind,
                timezone=tz,
            ),
        )

        self.assertEqual(resp.status_code, 302)
        duplicated = Event.objects.exclude(id=original.id).get(name=original.name)
        self.assertEqual(duplicated.timezone, tz)

    def test_duplicate_get_carries_over_utc_timezone(self):
        # Reproduces issue #88: duplicating an event without a location, but
        # with timezone set to UTC, dropped the timezone setting because the
        # widget rendered the field as hidden/blank instead of pre-selecting UTC.
        original = Event.objects.create(
            name="UTC Meetup",
            start=pytz.UTC.localize(datetime(2027, 6, 15, 18, 0)),
            kind="MEET",
            # This is the value the form actually stores for "UTC": babel
            # normalizes it to "Etc/UTC", which isn't in pytz.common_timezones.
            timezone="Etc/UTC",
        )

        resp = self.client.get(f"/event/{original.id}/duplicate/")

        self.assertEqual(resp.status_code, 200)
        content = resp.content.decode()
        self.assertIn("<option selected>UTC</option>", content)
        select_start = content.index("<select")
        select_end = content.index(">", select_start)
        self.assertNotIn("hidden", content[select_start:select_end])


class EditEventTimezoneTest(AuthenticatedTestCase):
    def test_edit_utc_event_shows_timezone_field(self):
        evt = Event.objects.create(
            name="UTC Meetup",
            start=pytz.UTC.localize(datetime(2027, 6, 15, 18, 0)),
            kind="MEET",
            # This is the value the form actually stores for "UTC": babel
            # normalizes it to "Etc/UTC", which isn't in pytz.common_timezones.
            timezone="Etc/UTC",
        )

        resp = self.client.get(f"/event/{evt.id}/change/")

        self.assertEqual(resp.status_code, 200)
        content = resp.content.decode()
        # The <select> must not be hidden, and "UTC" must be the selected option,
        # otherwise the timezone field appears blank when editing (issue #202).
        self.assertIn("<option selected>UTC</option>", content)
        select_start = content.index("<select")
        select_end = content.index(">", select_start)
        self.assertNotIn("hidden", content[select_start:select_end])


class NewEventTimezoneTest(AuthenticatedTestCase):
    def test_new_event_has_no_default_timezone(self):
        resp = self.client.get("/event/add/")

        self.assertRegex(resp.content.decode(), r'<select name="timezone"[^>]*>\s*<option value="">')

    def test_missing_timezone_is_reported(self):
        resp = self.client.post(
            "/event/add/",
            event_form_data(name="Online Meetup", start="2027-09-20 18:00:00", kind="MEET"),
        )

        self.assertContains(resp, "Please pick a time zone for events without a location.")
        self.assertFalse(Event.objects.exists())


class WholeDayEventTest(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.year = timezone.now().year + 1
        cls.event = Event.objects.create(
            name="All-day meetup",
            start=datetime(cls.year, 1, 2, 10, tzinfo=UTC),
            end=datetime(cls.year, 1, 2, 18, tzinfo=UTC),
            whole_day=True,
            kind="MEET",
            timezone="UTC",
        )

    def test_single_day_event_with_times_displays_date_only(self):
        resp = self.client.get(f"/event/{self.event.id}/")
        self.assertEqual(resp.status_code, 200)
        self.assertRegex(resp.content.decode(), rf'event-single-date">\s*2nd January {self.year} \(UTC\)\s*</div>')

    def test_api_human_date_omits_times_for_single_whole_day(self):
        for version in ("v1", "v2"):
            with self.subTest(version=version):
                resp = self.client.get(f"/api/{version}/events/", headers={"Accept-Language": "en"})
                self.assertEqual(resp.status_code, 200)
                date = resp.json()[0]["date"]
                self.assertEqual(date["human"], f"2nd January {self.year} (UTC)")
                self.assertTrue(date["whole_day"])
                end = self.event.end if version == "v2" else self.event.end.replace(tzinfo=None)
                self.assertEqual(datetime.fromisoformat(date["end"]), end)


class EventListTest(TestCase):
    def test_location_out_of_range(self):
        # Based on Sentry report OSM-CALENDAR-1W
        c = Client()
        resp = c.get("/events.ics?around=5564")  # The around parameter obviously doesn't make any sense.
        self.assertEqual(resp.status_code, 400)

    def test_location_radius_out_of_range(self):
        c = Client()
        resp = c.get("/events.ics?around=52,13&around_radius=260")  # The around radius parameter is too large.
        self.assertEqual(resp.status_code, 400)

    def test_location_around_50k(self):
        c = Client()
        resp = c.get("/events.ics?around=52,13")
        self.assertEqual(resp.status_code, 200)

    def test_location_bad_syntax(self):
        c = Client()
        resp = c.get("/events.ics?around=52\\,13")
        self.assertEqual(resp.status_code, 400)

    def test_location_around_dist(self):
        c = Client()
        resp = c.get("/events.ics?around=52,13&around_radius=5")
        self.assertEqual(resp.status_code, 200)
