from django.contrib.auth import get_user_model, password_validation
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import transaction
from django.utils import timezone
from django.utils.translation import gettext as _
from rest_framework import serializers
from rest_framework.exceptions import ValidationError

from .forms import TicketForm
from .lib import format_time_spent
from .models import CustomField, FollowUp, FollowUpAttachment, Ticket
from .update_ticket import update_ticket
from .user import HelpdeskUser


class DatatablesTicketSerializer(serializers.ModelSerializer):
    """
    A serializer for the Ticket model, returns data in the format as required by
    datatables for ticket_list.html. Called from staff.datatables_ticket_list.
    """

    ticket = serializers.SerializerMethodField()
    assigned_to = serializers.SerializerMethodField()
    submitter = serializers.SerializerMethodField()
    last_followup = serializers.SerializerMethodField()
    created = serializers.DateTimeField(format="iso-8601", read_only=True)
    due_date = serializers.DateTimeField(format="iso-8601", read_only=True)
    status = serializers.SerializerMethodField()
    status_badge_class = serializers.SerializerMethodField()
    row_class = serializers.SerializerMethodField()
    priority_badge_class = serializers.SerializerMethodField()
    time_spent = serializers.SerializerMethodField()
    queue = serializers.SerializerMethodField()
    kbitem = serializers.SerializerMethodField()

    class Meta:
        model = Ticket
        # fields = '__all__'
        fields = (
            "ticket",
            "id",
            "priority",
            "priority_badge_class",
            "title",
            "queue",
            "status",
            "status_badge_class",
            "created",
            "due_date",
            "assigned_to",
            "submitter",
            "last_followup",
            "row_class",
            "time_spent",
            "kbitem",
        )

    def get_queue(self, obj):
        return {"title": obj.queue.title, "id": obj.queue.id}

    def get_ticket(self, obj):
        return str(obj.id) + " " + obj.ticket

    def get_status(self, obj):
        return obj.get_status

    def get_status_badge_class(self, obj):
        return obj.get_status_badge_class

    def get_priority_badge_class(self, obj):
        return obj.get_priority_badge_class

    def get_assigned_to(self, obj):
        if obj.assigned_to:
            if obj.assigned_to.get_full_name():
                return obj.assigned_to.get_full_name()
            elif obj.assigned_to.email:
                return obj.assigned_to.email
            else:
                return obj.assigned_to.username
        else:
            return "None"

    def get_submitter(self, obj):
        return obj.submitter_email

    def get_time_spent(self, obj):
        return format_time_spent(obj.time_spent)

    def get_row_class(self, obj):
        return obj.get_priority_css_class

    def get_kbitem(self, obj):
        return obj.kbitem.title if obj.kbitem else ""

    def get_last_followup(self, obj):
        return obj.last_followup


class FollowUpAttachmentSerializer(serializers.ModelSerializer):
    class Meta:
        model = FollowUpAttachment
        fields = ("id", "followup", "file", "filename", "mime_type", "size")


class FollowUpSerializer(serializers.ModelSerializer):
    followupattachment_set = FollowUpAttachmentSerializer(many=True, read_only=True)
    attachments = serializers.ListField(
        child=serializers.FileField(), write_only=True, required=False
    )
    date = serializers.DateTimeField(read_only=True)

    class Meta:
        model = FollowUp
        fields = (
            "id",
            "ticket",
            "user",
            "title",
            "comment",
            "public",
            "new_status",
            "time_spent",
            "attachments",
            "followupattachment_set",
            "date",
            "message_id",
            "email_recipients",
        )
        read_only_fields = ("email_recipients",)

    def create(self, validated_data):
        if validated_data["user"]:
            user = validated_data["user"]
        else:
            user = self.context["request"].user
        return update_ticket(
            user=user,
            ticket=validated_data["ticket"],
            title=validated_data.get("title", None),
            comment=validated_data.get("comment", ""),
            files=validated_data.get("attachments", None),
            public=validated_data.get("public", False),
            new_status=validated_data.get("new_status", None),
            time_spent=validated_data.get("time_spent", None),
        )

    def update(self, instance, validated_data):
        # Who wrote a follow-up, which ticket it belongs to and the email
        # thread it answers are fixed once it exists.
        for field in ("user", "ticket", "message_id"):
            validated_data.pop(field, None)
        return super().update(instance, validated_data)


class UserSerializer(serializers.ModelSerializer):
    password = serializers.CharField(write_only=True)

    class Meta:
        model = get_user_model()
        fields = ("first_name", "last_name", "username", "email", "password")

    def validate(self, attrs):
        """Apply the project's AUTH_PASSWORD_VALIDATORS to the new password.

        `set_password()` hashes whatever it is handed, so without this the
        validators a deployment configured hold everywhere a password is set
        except here, and the API becomes the way around them.

        The validators run against an unsaved user built from the rest of the
        submitted fields, so the ones comparing a password to the account it
        belongs to, `UserAttributeSimilarityValidator` among them, have the
        username and email to compare against.
        """
        attrs = super().validate(attrs)
        password = attrs.get("password")
        if password is not None:
            user = get_user_model()(
                **{name: value for name, value in attrs.items() if name != "password"}
            )
            try:
                password_validation.validate_password(password, user)
            except DjangoValidationError as error:
                raise ValidationError({"password": error.messages}) from error
        return attrs

    def create(self, validated_data):
        """Build the account with the password already hashed.

        `ModelSerializer.create()` would hand `validated_data` straight to
        `objects.create()`, password included, and the plain text would go out
        in the INSERT before `set_password()` overwrote it. That row reaches
        the write-ahead log, the binary log, the replicas and any query log
        along the way, and nothing later removes it. Taking the password out
        first and hashing it before the one and only save keeps it out of every
        one of those.
        """
        password = validated_data.pop("password")
        user = self.Meta.model(**validated_data)
        user.is_active = True
        user.set_password(password)
        user.save()
        return user


class BaseTicketSerializer(serializers.ModelSerializer):
    # Every custom field is added as a `custom_<name>` field. Serializers
    # whose output reaches non-staff users set this to False so that
    # custom fields marked staff_only are left out.
    include_staff_only_custom_fields = True

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

        # Add custom fields
        custom_fields = CustomField.objects.all()
        if not self.include_staff_only_custom_fields:
            custom_fields = custom_fields.filter(staff_only=False)
        for field in custom_fields:
            self.fields[f"custom_{field.name}"] = field.build_api_field()


class PublicTicketListingSerializer(BaseTicketSerializer):
    """
    A serializer to be used by the public API for listing tickets. Don't expose private fields here!
    """

    include_staff_only_custom_fields = False

    ticket = serializers.SerializerMethodField()
    submitter = serializers.SerializerMethodField()
    created = serializers.DateTimeField(format="iso-8601", read_only=True)
    due_date = serializers.DateTimeField(format="iso-8601", read_only=True)
    status = serializers.SerializerMethodField()
    queue = serializers.SerializerMethodField()
    kbitem = serializers.SerializerMethodField()
    secret_key = serializers.CharField(read_only=True)

    class Meta:
        model = Ticket
        # fields = '__all__'
        fields = (
            "ticket",
            "id",
            "title",
            "queue",
            "status",
            "created",
            "due_date",
            "submitter",
            "kbitem",
            "secret_key",
        )

    def get_queue(self, obj):
        return {"title": obj.queue.title, "id": obj.queue.id}

    def get_ticket(self, obj):
        return str(obj.id) + " " + obj.ticket

    def get_status(self, obj):
        return obj.get_status

    def get_submitter(self, obj):
        return obj.submitter_email

    def get_kbitem(self, obj):
        """Title of the linked item, empty when the user cannot access it."""
        user = HelpdeskUser(self.context["request"].user)
        if obj.kbitem and user.can_access_kbcategory(obj.kbitem.category):
            return obj.kbitem.title
        return ""


class TicketSerializer(BaseTicketSerializer):
    followup_set = FollowUpSerializer(many=True, read_only=True)
    attachment = serializers.FileField(write_only=True, required=False)

    class Meta:
        model = Ticket
        fields = (
            "id",
            "queue",
            "title",
            "description",
            "resolution",
            "submitter_email",
            "assigned_to",
            "status",
            "on_hold",
            "priority",
            "due_date",
            "merged_to",
            "attachment",
            "followup_set",
        )

    def create(self, validated_data):
        """Use TicketForm to validate and create ticket"""
        queues = HelpdeskUser(self.context["request"].user).get_queues()
        queue_choices = [(q.id, q.title) for q in queues]
        data = validated_data.copy()
        data["body"] = data["description"]
        # TicketForm needs id for ForeignKey (not the instance themselves)
        data["queue"] = data["queue"].id
        if data.get("assigned_to"):
            data["assigned_to"] = data["assigned_to"].id
        if data.get("merged_to"):
            data["merged_to"] = data["merged_to"].id

        files = {"attachment": data.pop("attachment", None)}

        ticket_form = TicketForm(data=data, files=files, queue_choices=queue_choices)
        if ticket_form.is_valid():
            ticket = ticket_form.save(user=self.context["request"].user)
            ticket.set_custom_field_values()
            return ticket

        raise ValidationError(ticket_form.errors)

    def update(self, instance, validated_data):
        old_status = instance.status
        with transaction.atomic():
            instance = super().update(instance, validated_data)
            instance.save_custom_field_values(validated_data)
            if instance.status != old_status:
                self.record_status_change(instance)
        return instance

    def record_status_change(self, ticket):
        ticket.followup_set.create(
            date=timezone.now(),
            title=_("Status changed to %(status)s through the API")
            % {"status": ticket.get_status_display()},
            public=False,
            user=self.context["request"].user,
            new_status=ticket.status,
            email_recipients=[],
        )
