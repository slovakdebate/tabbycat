import json

from django import forms
from django.contrib.auth import get_user_model
from django.contrib.auth.forms import SetPasswordForm, UserCreationForm, UsernameField
from django.contrib.auth.tokens import default_token_generator
from django.contrib.sites.shortcuts import get_current_site
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.core.mail import EmailMultiAlternatives
from django.core.validators import validate_email
from django.db import transaction
from django.template import loader
from django.utils.encoding import force_bytes
from django.utils.http import urlsafe_base64_encode
from django.utils.translation import gettext_lazy as _

from notifications.email_tracking import build_hook_id, send_tracked_emails, tournament_from_email
from notifications.models import BulkNotification, SentMessage

from .models import Group, Membership, UserPermission
from .permissions import PERM_CACHE_KEY, Permission


PERMISSION_GROUPS = (
    (_("Conflicts"), (
        Permission.VIEW_ADJ_TEAM_CONFLICTS,
        Permission.EDIT_ADJ_TEAM_CONFLICTS,
        Permission.VIEW_ADJ_ADJ_CONFLICTS,
        Permission.EDIT_ADJ_ADJ_CONFLICTS,
        Permission.VIEW_ADJ_INST_CONFLICTS,
        Permission.EDIT_ADJ_INST_CONFLICTS,
        Permission.VIEW_TEAM_INST_CONFLICTS,
        Permission.EDIT_TEAM_INST_CONFLICTS,
    )),
    (_("Participants"), (
        Permission.VIEW_TEAMS,
        Permission.ADD_TEAMS,
        Permission.DELETE_SPEAKER,
        Permission.VIEW_DECODED_TEAMS,
        Permission.VIEW_ANONYMOUS,
        Permission.VIEW_ADJUDICATORS,
        Permission.ADD_ADJUDICATORS,
        Permission.VIEW_ROOMS,
        Permission.ADD_ROOMS,
        Permission.VIEW_INSTITUTIONS,
        Permission.ADD_INSTITUTIONS,
        Permission.VIEW_PARTICIPANTS,
        Permission.VIEW_PARTICIPANT_GENDER,
        Permission.VIEW_PARTICIPANT_CONTACT,
        Permission.VIEW_PARTICIPANT_DECODED,
        Permission.VIEW_PARTICIPANT_INST,
    )),
    (_("Availability"), (
        Permission.VIEW_ROUNDAVAILABILITIES_TEAM,
        Permission.VIEW_ROUNDAVAILABILITIES_ADJ,
        Permission.VIEW_ROUNDAVAILABILITIES_VENUE,
        Permission.EDIT_ROUNDAVAILABILITIES_TEAM,
        Permission.EDIT_ROUNDAVAILABILITIES_ADJ,
        Permission.EDIT_ROUNDAVAILABILITIES_VENUE,
        Permission.VIEW_ROUNDAVAILABILITIES,
        Permission.EDIT_ROUNDAVAILABILITIES,
    )),
    (_("Rooms"), (
        Permission.VIEW_ROOMCONSTRAINTS,
        Permission.VIEW_ROOMCATEGORIES,
        Permission.EDIT_ROOMCONSTRAINTS,
        Permission.EDIT_ROOMCATEGORIES,
    )),
    (_("Pairing"), (
        Permission.VIEW_DEBATE,
        Permission.VIEW_ADMIN_DRAW,
        Permission.GENERATE_DEBATE,
        Permission.DELETE_DEBATE,
        Permission.EDIT_DEBATETEAMS,
        Permission.VIEW_DEBATEADJUDICATORS,
        Permission.EDIT_DEBATEADJUDICATORS,
        Permission.VIEW_ROOMALLOCATIONS,
        Permission.EDIT_ROOMALLOCATIONS,
        Permission.EDIT_ALLOCATESIDES,
        Permission.VIEW_BRIEFING_DRAW,
        Permission.DISPLAY_MOTION,
        Permission.VIEW_PREFORMEDPANELS,
        Permission.EDIT_PREFORMEDPANELS,
    )),
    (_("Ballots and Results"), (
        Permission.ACCESS_ASSISTANT,
        Permission.VIEW_NEW_BALLOTSUBMISSIONS,
        Permission.EDIT_OLD_BALLOTSUBMISSIONS,
        Permission.VIEW_BALLOTSUBMISSIONS,
        Permission.EDIT_BALLOTSUBMISSIONS,
        Permission.ADD_BALLOTSUBMISSIONS,
        Permission.MARK_BALLOTSUBMISSIONS,
        Permission.MARK_OTHERS_BALLOTSUBMISSIONS,
        Permission.VIEW_BALLOTSUBMISSION_GRAPH,
        Permission.VIEW_RESULTS,
    )),
    (_("Motions and Release"), (
        Permission.VIEW_MOTION,
        Permission.EDIT_MOTION,
        Permission.RELEASE_DRAW,
        Permission.RELEASE_MOTION,
        Permission.UNRELEASE_DRAW,
        Permission.UNRELEASE_MOTION,
        Permission.EDIT_STARTTIME,
    )),
    (_("Standings"), (
        Permission.VIEW_STANDINGS_OVERVIEW,
        Permission.VIEW_TEAMSTANDINGS,
        Permission.VIEW_SPEAKERSSTANDINGS,
        Permission.VIEW_REPLIESSTANDINGS,
        Permission.VIEW_MOTIONSTAB,
        Permission.VIEW_DIVERSITYTAB,
    )),
    (_("Feedback"), (
        Permission.VIEW_FEEDBACK_OVERVIEW,
        Permission.EDIT_BASEJUDGESCORES_IND,
        Permission.VIEW_FEEDBACK,
        Permission.EDIT_FEEDBACK_IGNORE,
        Permission.EDIT_FEEDBACK_CONFIRM,
        Permission.VIEW_FEEDBACK_UNSUBMITTED,
        Permission.ADD_FEEDBACK,
        Permission.EDIT_FEEDBACKQUESTION,
        Permission.EDIT_ADJ_TESTER,
    )),
    (_("Breaks"), (
        Permission.VIEW_ADJ_BREAK,
        Permission.EDIT_ADJ_BREAK,
        Permission.EDIT_BREAK_ELIGIBILITY,
        Permission.VIEW_BREAK_ELIGIBILITY,
        Permission.EDIT_BREAK_CATEGORIES,
        Permission.VIEW_BREAK_CATEGORIES,
        Permission.VIEW_SPEAKER_CATEGORIES,
        Permission.EDIT_SPEAKER_CATEGORIES,
        Permission.VIEW_SPEAKER_ELIGIBILITY,
        Permission.EDIT_SPEAKER_ELIGIBILITY,
        Permission.VIEW_BREAK_OVERVIEW,
        Permission.VIEW_BREAK,
        Permission.GENERATE_BREAK,
    )),
    (_("Check-Ins and Private URLs"), (
        Permission.VIEW_PRIVATE_URLS,
        Permission.GENERATE_PRIVATE_URLS,
        Permission.VIEW_CHECKIN,
        Permission.EDIT_PARTICIPANT_CHECKIN,
        Permission.EDIT_ROOM_CHECKIN,
        Permission.EDIT_DEBATE_CHECKIN,
    )),
    (_("Rounds and Schedule"), (
        Permission.EDIT_ROUND,
        Permission.DELETE_ROUND,
        Permission.CREATE_ROUND,
        Permission.CONFIRM_ROUND,
        Permission.SILENCE_ROUND,
        Permission.EDIT_EVENTS,
        Permission.VIEW_EVENTS,
    )),
    (_("Settings, Data and Registration"), (
        Permission.VIEW_ACTIONLOGENTRIES,
        Permission.VIEW_EMAIL_STATUSES,
        Permission.SEND_EMAILS,
        Permission.EXPORT_XML,
        Permission.VIEW_SETTINGS,
        Permission.EDIT_SETTINGS,
        Permission.EDIT_QUESTIONS,
        Permission.DELETE_QUESTIONS,
        Permission.VIEW_CUSTOM_ANSWERS,
        Permission.VIEW_REGISTRATION,
        Permission.EDIT_REGISTRATION,
        Permission.EDIT_REGISTRATION_SLOTS,
        Permission.CONFIRM_REGISTRATION,
    )),
)

User = get_user_model()


class SuperuserCreationForm(UserCreationForm):
    """A form that creates a superuser from the given username and password."""

    class Meta(UserCreationForm.Meta):
        fields = ("username", "email")
        labels = {"email": _("Email address")}

    def save(self, commit=True):
        user = super().save(commit=False)
        user.is_staff = True
        user.is_superuser = True
        if commit:
            user.save()
        return user


def split_email_addresses(data: str) -> list[str]:
    items = data.replace('\t', '\n').replace(',', '\n')
    items = items.split('\n')
    items = [item.strip() for item in items]
    return [item for item in items if item]


class InviteUserForm(forms.Form):
    emails = forms.CharField(
        label=_("Email addresses"),
        help_text=_("Separate multiple addresses with commas or new lines."),
        widget=forms.Textarea(attrs={'rows': 3}),
    )

    def __init__(self, tournament, *args, **kwargs):
        self.tournament = tournament
        super().__init__(*args, **kwargs)
        self.fields['role'] = forms.ModelChoiceField(queryset=tournament.group_set.all())

    def clean_emails(self):
        emails = split_email_addresses(self.cleaned_data['emails'])
        if len(emails) == 0:
            raise forms.ValidationError(_("Enter at least one email address."))

        seen = set()
        for email in emails:
            try:
                validate_email(email)
            except ValidationError:
                raise forms.ValidationError(_("%(email)s is not a valid email address.") % {'email': email})
            if email.lower() in seen:
                raise forms.ValidationError(_("Duplicate email address: %(email)s") % {'email': email})
            seen.add(email.lower())

        return emails

    @staticmethod
    def _get_unused_username(email):
        # Only a placeholder: invitees choose their username when accepting. The
        # address is only taken if someone chose it as their own username.
        max_length = User._meta.get_field('username').max_length
        username = email[:max_length]
        suffix = 1
        while User.objects.filter(username__iexact=username).exists():
            suffix += 1
            username = f"{email[:max_length - len(str(suffix))]}{suffix}"
        return username

    def _get_or_create_user(self, email):
        user, created = User.objects.get_or_create(
            email=email,
            defaults={
                'username': lambda: self._get_unused_username(email),
            },
        )
        Membership.objects.get_or_create(
            user=user,
            group=self.cleaned_data['role'],
        )
        return user, created

    def save(
        self,
        request,
        subject_template_name,
        email_template_name,
        html_email_template_name=None,
        token_generator=default_token_generator,
        extra_email_context=None,
    ):
        current_site = get_current_site(request)
        from_email, reply_to = tournament_from_email(self.tournament)

        bulk_notification = BulkNotification.objects.create(
            event=BulkNotification.EventType.USER_INVITE,
            tournament=self.tournament,
            subject_template=subject_template_name,
            body_template=email_template_name,
        )

        messages = []
        records = []
        email_field_name = User.get_email_field_name()
        extra_email_context = {**(extra_email_context or {}), 'tournament': self.tournament}

        for email in self.cleaned_data['emails']:
            user, created = self._get_or_create_user(email)
            if created and user.password and user.has_usable_password():
                # Don't send email to user if they already created their account
                continue
            user_email = getattr(user, email_field_name)
            user_pk_bytes = force_bytes(User._meta.pk.value_to_string(user))
            context = {
                "email": user_email,
                "domain": current_site.domain,
                "site_name": current_site.name,
                "uid": urlsafe_base64_encode(user_pk_bytes),
                "user": user,
                "token": token_generator.make_token(user),
                "protocol": "https" if request.is_secure() else "http",
                **extra_email_context,
            }

            subject = loader.render_to_string(subject_template_name, context)
            subject = "".join(subject.splitlines())
            body = loader.render_to_string(email_template_name, context)

            hook_id = build_hook_id(bulk_notification.id, user.pk)
            message = EmailMultiAlternatives(
                subject, body, from_email, [user_email],
                reply_to=reply_to,
                headers={
                    'X-SMTPAPI': json.dumps({'unique_args': {'hook-id': hook_id}}),
                },
            )
            if html_email_template_name is not None:
                html_email = loader.render_to_string(html_email_template_name, context)
                message.attach_alternative(html_email, "text/html")

            messages.append(message)

            raw_message = message.message()
            records.append(SentMessage(
                email=user_email,
                method=SentMessage.METHOD_TYPE_EMAIL,
                context={'email': user_email, 'user_id': user.pk},
                message_id=raw_message['Message-ID'],
                hook_id=hook_id,
                notification=bulk_notification,
            ))

        send_tracked_emails(messages, records)
        return len(messages)


class AcceptInvitationForm(SetPasswordForm):
    username = UsernameField(label=_("Username"), help_text=get_user_model()._meta.get_field('username').help_text)

    field_order = ('username', 'new_password1', 'new_password2')

    def clean_username(self):
        username = self.cleaned_data['username']
        if User.objects.filter(username__iexact=username).exclude(pk=self.user.pk).exists():
            raise self.user.unique_error_message(User, ['username'])
        return username

    def save(self, commit=True):
        self.user.username = self.cleaned_data['username']
        return super().save(commit=commit)


class RoleForm(forms.Form):
    role_id = forms.ModelChoiceField(queryset=Group.objects.none(), widget=forms.HiddenInput, required=False)
    name = forms.CharField(max_length=100, label=_("Role name"))
    permissions = forms.MultipleChoiceField(
        choices=Permission.choices,
        widget=forms.CheckboxSelectMultiple,
        required=False,
        label=_("Permissions"),
    )

    def __init__(self, tournament, *args, instance=None, **kwargs):
        self.tournament = tournament
        self.instance = instance
        initial = kwargs.pop('initial', {})
        if instance is not None:
            initial = {
                **initial,
                'role_id': instance.pk,
                'name': instance.name,
                'permissions': instance.permissions,
            }
        super().__init__(*args, initial=initial, **kwargs)
        self.fields['role_id'].queryset = tournament.group_set.all()

    def clean_name(self):
        name = self.cleaned_data['name'].strip()
        qs = self.tournament.group_set.filter(name__iexact=name)
        role = self.cleaned_data.get('role_id') or self.instance
        if role is not None:
            qs = qs.exclude(pk=role.pk)
        if qs.exists():
            raise forms.ValidationError(_("A role with this name already exists in this tournament."))
        return name

    def save(self):
        role = self.cleaned_data.get('role_id') or self.instance
        permissions = self.cleaned_data['permissions']
        old_permissions = set(role.permissions) if role is not None else set()

        if role is None:
            role = Group(tournament=self.tournament)

        role.name = self.cleaned_data['name']
        role.permissions = permissions
        role.save()

        self._clear_membership_permission_cache(role, old_permissions | set(permissions))
        self.instance = role
        return role

    def _clear_membership_permission_cache(self, role, permissions):
        if not permissions:
            return
        cache.delete_many([
            PERM_CACHE_KEY % (user_id, self.tournament.slug, permission)
            for user_id in role.users.values_list('id', flat=True)
            for permission in permissions
        ])


class AssignUserRolesForm(forms.Form):
    user = forms.ModelChoiceField(queryset=get_user_model().objects.none(), label=_("User"))
    roles = forms.ModelMultipleChoiceField(
        queryset=Group.objects.none(),
        widget=forms.CheckboxSelectMultiple,
        required=False,
        label=_("Roles"),
    )
    direct_permissions = forms.MultipleChoiceField(
        choices=Permission.choices,
        widget=forms.CheckboxSelectMultiple,
        required=False,
        label=_("Individual permissions"),
        help_text=_("Optional permissions granted directly to this user, in addition to their roles."),
    )

    def __init__(self, tournament, *args, user_instance=None, **kwargs):
        self.tournament = tournament
        self.user_instance = user_instance
        initial = kwargs.pop('initial', {})
        if user_instance is not None:
            initial = {
                **initial,
                'user': user_instance.pk,
                'roles': list(user_instance.group_set.filter(tournament=tournament).values_list('pk', flat=True)),
                'direct_permissions': list(user_instance.userpermission_set.filter(
                    tournament=tournament).values_list('permission', flat=True)),
            }
        super().__init__(*args, initial=initial, **kwargs)
        self.fields['user'].queryset = get_user_model().objects.order_by('username', 'email')
        self.fields['roles'].queryset = tournament.group_set.order_by('name')

    @transaction.atomic
    def save(self):
        user = self.cleaned_data['user']
        selected_roles = list(self.cleaned_data['roles'])
        selected_permissions = set(self.cleaned_data['direct_permissions'])
        current_memberships = list(Membership.objects.filter(
            user=user, group__tournament=self.tournament).select_related('group'))
        current_permissions = set(UserPermission.objects.filter(
            user=user, tournament=self.tournament).values_list('permission', flat=True))

        selected_role_ids = {role.pk for role in selected_roles}
        current_role_ids = {membership.group_id for membership in current_memberships}
        affected_permissions = (
            set().union(*(membership.group.permissions for membership in current_memberships)) |
            set().union(*(role.permissions for role in selected_roles)) |
            current_permissions |
            selected_permissions
        )

        Membership.objects.filter(
            user=user, group__tournament=self.tournament).exclude(group_id__in=selected_role_ids).delete()
        for role in selected_roles:
            if role.pk not in current_role_ids:
                Membership.objects.create(user=user, group=role)

        UserPermission.objects.filter(
            user=user, tournament=self.tournament).exclude(permission__in=selected_permissions).delete()
        for permission in selected_permissions - current_permissions:
            UserPermission.objects.create(user=user, tournament=self.tournament, permission=permission)

        if affected_permissions:
            cache.delete_many([
                PERM_CACHE_KEY % (user.pk, self.tournament.slug, permission)
                for permission in affected_permissions
            ])

        return user
