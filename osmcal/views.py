import json
from datetime import datetime, timedelta

from django.conf import settings
from django.contrib.auth import login as dj_login
from django.contrib.auth import logout as dj_logout
from django.contrib.auth.decorators import login_required
from django.contrib.gis.db.models.functions import Distance
from django.contrib.gis.geos import Point
from django.contrib.syndication.views import Feed
from django.core.exceptions import BadRequest, PermissionDenied
from django.db import transaction
from django.db.models import F, Q
from django.db.models.expressions import Func
from django.db.models.fields import DateTimeField
from django.forms import formset_factory
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.utils.http import url_has_allowed_host_and_scheme
from django.views import View
from django.views.generic.base import TemplateView
from pytz import UTC

from osmcal import oauth

from . import forms, osmuser
from .cache import cacheable, mark_cacheable
from .ical import encode_event, encode_events
from .models import (
    Event,
    EventLog,
    EventParticipation,
    ParticipationAnswer,
    ParticipationQuestion,
    ParticipationQuestionChoice,
    User,
)


class LocalDateTime(Func):
    template = "%(expressions)s"
    arg_joiner = " AT TIME ZONE "
    arity = 2

    output_field = DateTimeField()


class EventListView(View):
    def filter_queryset(self, qs, **kwargs):
        return qs.filter(Q(start__gte=kwargs["after"]) | Q(end__gte=kwargs["after"])).order_by("local_start")

    def filter_around(self, filter_around, filter_around_radius, upcoming_events):
        MAX_FILTER_RADIUS = 250
        if filter_around_radius:
            dist = float(filter_around_radius)
            if dist <= 0 or dist > MAX_FILTER_RADIUS:
                raise BadRequest("filter_around_radius invalid")
        else:
            dist = 50
        try:
            filter_around = [float(x) for x in filter_around.split(",")]
        except ValueError:
            raise BadRequest("invalid lat/lon")
        if len(filter_around) == 2:  # noqa: PLR2004
            lat = filter_around[0]
            lon = filter_around[1]
        else:
            raise BadRequest("filter_around invalid")
        pt = Point(lon, lat, srid=4326)
        return upcoming_events.annotate(distance=Distance("location", pt)).filter(
            distance__lte=dist * 1000  # dist variable contains km, filter must be in meters
        )

    def get_queryset(self, params, after=None):
        if after is None:
            after = timezone.now().replace(hour=0, minute=0, second=0, microsecond=0)

        upcoming_events = self.filter_queryset(
            Event.objects.filter(hidden=False).annotate(local_start=LocalDateTime(F("start"), F("timezone"))),
            after=after,
        )

        COUNTRY_CODE_LENGTH = 2
        filter_to_country = params.get("in", None)
        if filter_to_country and len(filter_to_country) == COUNTRY_CODE_LENGTH:
            upcoming_events = upcoming_events.filter(location_address__country_code=filter_to_country.lower())
        elif filter_to_country:
            upcoming_events = upcoming_events.filter(location_address__country=filter_to_country)

        filter_around = params.get("around", None)
        if filter_around:
            filter_around_radius = params.get("around_radius", None)
            upcoming_events = self.filter_around(filter_around, filter_around_radius, upcoming_events)

        days = params.get("days", None)
        if days:
            upcoming_events = upcoming_events.filter(start__lte=timezone.now() + timedelta(days=int(days)))

        return upcoming_events


class Homepage(EventListView):
    def get(self, request, *args, **kwargs):
        upcoming_events = self.get_queryset(request.GET)

        country_list = (
            Event.objects.order_by("location_address__country")
            .filter(location_address__country__isnull=False)
            .values_list("location_address__country", flat=True)
            .distinct()
        )

        response = render(
            request,
            "osmcal/homepage.html",
            context={
                "user": request.user,
                "events": upcoming_events,
                "country_list": country_list,
                "filter": {
                    "in": request.GET.get("in", None),
                    "around": request.GET.get("around", None),
                },
            },
        )
        if not request.user.is_authenticated:
            mark_cacheable(response, max_age=60)
        return response


class SubscriptionInfo(TemplateView):
    template_name = "osmcal/subscription_info.html"


class PastEvents(EventListView):
    PAGESIZE = 20

    def filter_queryset(self, qs, **kwargs):
        return qs.filter(start__lte=timezone.now()).order_by("-local_start")

    def get(self, request, page=1, **kwargs):
        evts = self.get_queryset(request.GET)
        has_more = False
        if evts.count() > page * self.PAGESIZE:
            has_more = True

        return render(
            request,
            "osmcal/events_past.html",
            context={
                "page": page,
                "events": evts[self.PAGESIZE * (page - 1) : self.PAGESIZE * page],
                "has_more": has_more,
            },
        )


class EventFeed(Feed, EventListView):
    title = "OpenStreetMap Events"
    link = "/events.rss"
    description_template = "osmcal/feeds/event_feed.html"

    def get_object(self, request, **kwargs):
        return self.get_queryset(request.GET)

    def items(self, obj):
        return obj

    def item_title(self, item):
        return item.name

    def item_link(self, item):
        return reverse("event", kwargs={"event_id": item.id})

    def item_guid(self, obj):
        return "osmcal-event-{}".format(obj.id)

    def item_guid_is_permalink(self, obj):
        return False


class EventView(View):
    def get(self, request, event_id):
        event = get_object_or_404(Event, id=event_id)
        authors = event.log.all().distinct("created_by")
        current_user_may_hide_event = HideEventBase.user_is_permitted(event, request.user)

        user_is_joining = False
        if not request.user.is_anonymous:
            user_is_joining = event.participation.filter(user=request.user).exists()

        return render(
            request,
            "osmcal/event.html",
            context={
                "event": event,
                "user_is_joining": user_is_joining,
                "authors": authors,
                "current_user_may_hide_event": current_user_may_hide_event,
            },
        )


class EventParticipants(TemplateView):
    template_name = "osmcal/event_participants.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        event_id = kwargs["event_id"]
        # TODO: validate event_id
        context["event"] = Event.objects.get(id=event_id)
        if context["event"].questions.count() > 0:
            # The following monstrosity will convert the answers into a table:
            context["answers"] = User.objects.raw(
                """
            SELECT
                u.id,
                u.name AS user_name,
                q.question_text AS question_text,
                e.added_on AS added_on,
                COALESCE(c.text, a.answer) AS answer
            FROM
                osmcal_user AS u
            JOIN osmcal_eventparticipation as e ON e.user_id = u.id
            LEFT JOIN osmcal_participationquestion as q ON q.event_id = e.event_id
            LEFT JOIN osmcal_participationanswer as a ON (a.question_id = q.id AND a.user_id = e.user_id)
            LEFT JOIN osmcal_participationquestionchoice as c ON (
                c.question_id = q.id AND
                q.answer_type = 'CHOI' AND
                CASE WHEN a.answer::int = c.id THEN true ELSE false END
            )
            WHERE e.event_id = %s
            ORDER BY e.id, a.user_id, q.id""",
                (event_id,),
            )
        return context


class JoinEvent(View):
    def survey(self, request, evt):
        question_form = forms.QuestionnaireForm
        return render(
            request,
            "osmcal/event_survey.html",
            context={"event": evt, "form": question_form(evt.questions.all())},
        )

    @method_decorator(login_required)
    def get(self, request, event_id):
        evt = Event.objects.get(id=event_id)
        if evt.questions.count() > 0:
            return self.survey(request, evt)

        return render(request, "osmcal/event_join.html", context={"event": evt})

    @method_decorator(login_required)
    def post(self, request, event_id):
        evt = Event.objects.get(id=event_id)
        questions = evt.questions.all()
        answers = None

        if questions:
            if request.POST.get("signup-answers"):
                question_form = forms.QuestionnaireForm
                form = question_form(questions, data=request.POST)
                form.is_valid()
                answers = form.cleaned_data
            else:
                return self.survey(request, evt)

        ep, _ = EventParticipation.objects.update_or_create(event=evt, user=request.user)
        if answers:
            for qid, answer in answers.items():
                ParticipationAnswer.objects.update_or_create(
                    question_id=qid,
                    user=request.user,
                    defaults={"answer": answer},
                )
        ep.save()
        return redirect(reverse("event", kwargs={"event_id": event_id}))


class UnjoinEvent(View):
    @method_decorator(login_required)
    def post(self, request, event_id):
        EventParticipation.objects.get(event__id=event_id, user=request.user).delete()
        # TODO: Remove ParticipationAnswers
        return redirect(reverse("event", kwargs={"event_id": event_id}))


@cacheable(max_age=86400)
def robots_txt(request):
    lines = [
        "User-agent: *",
        "Disallow: /oauth/",
        "Disallow: /login/",
        "Disallow: /logout/",
        "Disallow: /me/",
    ]
    return HttpResponse("\n".join(lines) + "\n", content_type="text/plain")


def login(request):
    return render(request, "osmcal/login.html", context={"next": request.GET.get("next", None)})


def logout(request):
    dj_logout(request)
    return redirect("/")


class MockLogin(View):
    def get(self, request):
        if not settings.DEBUG:
            # This URL should not be available in prod, but let's double check here.
            return redirect("/")

        try:
            user = User.objects.get(id=1)
        except User.DoesNotExist:
            user = User.objects.create(id=1, name="some_dummy_user")
        dj_login(request, user)
        return redirect(request.GET.get("next", "/"))


class CancelEventMixin:
    def set_event_staus(self, request, event_id, cancelled: bool):
        event = get_object_or_404(Event, id=event_id)

        # We don't need an event form as such, but we will use the to_json method
        # to be able to save the current data as a log entry.
        event_form = forms.EventForm(request.POST)
        event_form.is_valid()
        EventLog.objects.create(created_by=request.user, event=event, data=event_form.to_json())

        event.cancelled = cancelled
        event.save()


class CancelEvent(View, CancelEventMixin):
    @method_decorator(login_required)
    def post(self, request, event_id=None):
        self.set_event_staus(request, event_id, True)
        return redirect(reverse("event", kwargs={"event_id": event_id}))


class UncancelEvent(View, CancelEventMixin):
    @method_decorator(login_required)
    def post(self, request, event_id=None):
        self.set_event_staus(request, event_id, False)
        return redirect(reverse("event", kwargs={"event_id": event_id}))


class EditEvent(View):
    def _question_formset(self, request):
        QuestionFormSet = formset_factory(forms.QuestionForm)
        question_formset = QuestionFormSet(request.POST, prefix="questions")
        return question_formset

    def _questions_json(self, questions, drafts=()):
        q = []
        for question in questions:
            q.append(
                {
                    "text": question.question_text,
                    "type": question.answer_type,
                    "mandatory": question.mandatory,
                    "choices": [{"text": x.text} for x in question.choices.all()],
                    "frozen": True,
                }
            )
        for draft in drafts:
            lines = (draft["choices"].value() or "").splitlines()
            q.append(
                {
                    "text": draft["question_text"].value(),
                    "type": draft["answer_type"].value(),
                    "mandatory": draft["mandatory"].value(),
                    "choices": [{"text": line} for line in lines] or [{}],
                    "errors": [error for errors in draft.errors.values() for error in errors],
                }
            )
        return json.dumps(q)

    def _save_question_data(self, evt, qd):
        choices = qd.pop("choices", [])
        pq = ParticipationQuestion.objects.create(**qd)
        pq.event = evt
        for choice in choices:
            ParticipationQuestionChoice.objects.create(text=choice, question=pq)
        pq.save()

    def render(self, request, ctx):
        ctx["debug"] = settings.DEBUG
        # For existing events, we need to consider the local timezone,
        # otherwise we're just using UTC and converting it later.
        try:
            ctx["tz"] = ctx["event"].timezone
        except (AttributeError, KeyError):
            ctx["tz"] = UTC
        return render(request, "osmcal/event_form.html", ctx)

    @method_decorator(login_required)
    def get(self, request, event_id=None):
        form = forms.EventForm()
        questions = []
        question_formset = None
        evt = None
        if event_id is not None:
            evt = Event.objects.get(id=event_id)
            questions = evt.questions.all()
            form = forms.EventForm(instance=evt)
            question_formset = self._question_formset(request)
        return self.render(
            request,
            {
                "form": form,
                "question_formset": question_formset,
                "questions": self._questions_json(questions),
                "event": evt,
            },
        )

    @method_decorator(login_required)
    @transaction.atomic
    def post(self, request, event_id=None):
        form = forms.EventForm(request.POST)
        question_formset = self._question_formset(request)

        if event_id is not None:
            form = forms.EventForm(request.POST, instance=Event.objects.get(id=event_id))

        drafts = [qf for qf in question_formset.extra_forms if qf.has_changed()]
        if form.is_valid() and all(qf.is_valid() for qf in drafts):
            if request.user.is_banned:
                # User is shadow-banned, let's pretend the event got saved
                # and display a fake rendered page for them.
                return render(
                    request,
                    "osmcal/event.html",
                    context={
                        "event": Event(id=2000000, **form.cleaned_data),
                    },
                )

            if event_id is None:
                evt = Event.objects.create(**form.cleaned_data)
                evt.created_by = request.user
                evt.save()
                EventLog.objects.create(created_by=request.user, event=evt, data=form.to_json())
            else:
                evt = form.save()
                EventLog.objects.create(created_by=request.user, event_id=event_id, data=form.to_json())

            for draft in drafts:
                self._save_question_data(evt, draft.cleaned_data)
            return redirect(reverse("event", kwargs={"event_id": evt.id}))

        evt = form.instance if event_id is not None else None
        questions = self._questions_json(evt.questions.all() if evt else [], drafts)
        return self.render(request, {"form": form, "questions": questions, "event": evt})


class DuplicateEvent(EditEvent):
    def dict_from_event(self, evt, fields):
        d = {}
        for field in fields:
            d[field] = getattr(evt, field)
        return d

    @method_decorator(login_required)
    def post(self, request, event_id):
        """we are stopping event_id from propagating,
        so the existing event won't be overwritten"""
        return super().post(request)

    @method_decorator(login_required)
    def get(self, request, event_id):
        old_evt = Event.objects.get(id=event_id)

        form_data = self.dict_from_event(
            old_evt,
            (
                "name",
                "whole_day",
                "link",
                "kind",
                "location_name",
                "location",
                "description",
                "timezone",
            ),
        )
        form_data["start"] = datetime.now().replace(
            hour=old_evt.start_localized.hour,
            minute=old_evt.start_localized.minute,
        )
        form = forms.EventForm(initial=form_data)
        form.cleaned_data = {}
        form.add_error("start", "please set")
        if old_evt.end:
            form.add_error("end", "please set")
        return self.render(request, {"form": form, "page_title": "New Event"})


class HideEventBase(View):
    @classmethod
    def user_is_permitted(cls, event, user):
        return user.is_authenticated and (user.is_moderator or event.originally_created_by == user)

    def change_to(self, hide_status: bool, event_id, request):
        evt = Event.objects.get(id=event_id)
        if not self.user_is_permitted(evt, request.user):
            raise PermissionDenied()
        evt.hidden = hide_status
        evt.save()


class HideEvent(HideEventBase):
    def post(self, request, event_id):
        hidden = True
        self.change_to(hidden, event_id, request)
        return redirect(reverse("event", kwargs={"event_id": event_id}))


class UnhideEvent(HideEventBase):
    def post(self, request, event_id):
        hidden = False
        self.change_to(hidden, event_id, request)
        return redirect(reverse("event", kwargs={"event_id": event_id}))


class EventICal(View):
    def get(self, request, event_id):
        evt = get_object_or_404(Event, pk=event_id)
        return HttpResponse(encode_event(evt), content_type="text/calendar")


class EventFeedICal(EventListView):
    def get(self, request):
        evts = self.get_queryset(request.GET, after=timezone.now() - timedelta(days=30))
        return HttpResponse(encode_events(evts), content_type="text/calendar")


OAUTH_FLOW_COOKIE = "oauth_flow"
OAUTH_FLOW_MAX_AGE_SECONDS = 15 * 60


def oauth_start(request):
    osm = oauth.get_oauth_session(request)
    auth_url, state = osm.authorization_url("https://www.openstreetmap.org/oauth2/authorize")
    response = redirect(auth_url)
    response.set_signed_cookie(
        OAUTH_FLOW_COOKIE,
        json.dumps({"state": state, "next": request.GET.get("next")}),
        max_age=OAUTH_FLOW_MAX_AGE_SECONDS,
        httponly=True,
        secure=not settings.DEBUG,
        samesite="Lax",
    )
    return response


def oauth_callback(request):
    raw_flow = request.get_signed_cookie(OAUTH_FLOW_COOKIE, default=None, max_age=OAUTH_FLOW_MAX_AGE_SECONDS)
    if raw_flow is None:
        raise BadRequest("OAuth flow expired or missing")
    flow = json.loads(raw_flow)

    osm = oauth.get_authenticated_session(request, state=flow["state"])
    osm_attrs = osmuser.get_user_attributes(osm)

    try:
        u = User.objects.get(osm_id=osm_attrs["osm_id"])
    except User.DoesNotExist:
        u = User.objects.create(osm_id=osm_attrs["osm_id"])

    u.name = osm_attrs["display_name"]
    u.home_location = osm_attrs.get("home_location", None)
    u.save()

    dj_login(request, u)

    next_redir = flow["next"]
    if next_redir and url_has_allowed_host_and_scheme(next_redir, allowed_hosts={request.get_host()}):
        response = redirect(next_redir)
    else:
        response = redirect("/login/")
    response.delete_cookie(OAUTH_FLOW_COOKIE)
    return response


class Documentation(TemplateView):
    template_name = "osmcal/documentation.html"


class CurrentUserView(TemplateView):
    template_name = "osmcal/user_self.html"

    @method_decorator(login_required)
    def get(self, request):
        return super().get(self, request)
