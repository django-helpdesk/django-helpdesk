from helpdesk.models import CustomField, KBItem, Queue
from helpdesk.user import huser_from_request


class AbstractCreateTicketMixin:
    def get_initial(self):
        initial_data = {}
        request = self.request
        try:
            initial_data["queue"] = Queue.objects.get(
                slug=request.GET.get("queue", None)
            ).id
        except Queue.DoesNotExist:
            pass
        u = request.user
        if (
            u.is_authenticated
            and u.usersettings_helpdesk.use_email_as_submitter
            and u.email
        ):
            initial_data["submitter_email"] = u.email

        query_param_fields = ["submitter_email", "title", "body", "queue", "kbitem"]
        custom_fields = [
            f"custom_{f.name}" for f in CustomField.objects.filter(staff_only=False)
        ]
        query_param_fields += custom_fields
        for qpf in query_param_fields:
            initial_data[qpf] = request.GET.get(qpf, initial_data.get(qpf, ""))

        return initial_data

    def get_form_kwargs(self, *args, **kwargs):
        kwargs = super().get_form_kwargs(*args, **kwargs)
        kbitem = self.request.GET.get(
            "kbitem",
            self.request.POST.get("kbitem", None),
        )
        if kbitem:
            try:
                category = KBItem.objects.get(pk=int(kbitem)).category
            except (ValueError, KBItem.DoesNotExist):
                return kwargs
            # The form offers every item of the category by title.
            if huser_from_request(self.request).can_access_kbcategory(category):
                kwargs["kbcategory"] = category
        return kwargs
