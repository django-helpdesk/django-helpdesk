Upgrading
=========

This page lists the changes that may require action when you upgrade
``django-helpdesk``, by the version that introduced them. Read every section
newer than the version you are upgrading from. Versions that are not listed have
no specific instructions.

For the general steps, such as applying migrations, see :doc:`install`. The
other changes are described in the `release notes
<https://github.com/django-helpdesk/django-helpdesk/releases>`_.

.. For contributors: only add changes that require action or may break an
   existing installation. Put them under an "Unreleased" heading above the
   latest version. When the version is released, rename the heading and link
   it to its release notes.

Unreleased
----------

"Days until closed" averages use the closing date
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

The averages on the reports page and in the "Days until ticket closed by
Month" report will change after upgrading. They now run from the date a ticket
was opened to the date it was last closed, and only include tickets that are
currently closed. Previously they ran to the last modification, so any
activity after closing increased them. Closed tickets without a recorded
closing still use their last modification date.

For merges made after upgrading, reports ignore closing dates from tickets
merged into the main ticket. If the merge changes the main ticket's status,
its history includes a private follow-up recording that change. Earlier
merges did not record which ticket each follow-up came from, so the migration
cannot reliably correct their closing dates.

Status changes on the Kanban board, through the API and in the admin are recorded
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Moving a card to another column on the Kanban board now adds a private
follow-up to the ticket with the new status. Changing a ticket's status with a
``PUT`` or ``PATCH`` request to ``/api/tickets/<ticket-id>``, or by editing the
ticket in the Django admin, does the same. No e-mail is sent for these
follow-ups, but they appear in the ticket's history and in the ``followup_set``
returned by the API. Status changes made these ways before upgrading are not
added retroactively.

`2.6.4 <https://github.com/django-helpdesk/django-helpdesk/releases/tag/v2.6.4>`__
----------------------------------------------------------------------------------

Comments are no longer Django templates
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Variables such as ``{{ ticket.title }}`` or ``{{ queue.title }}`` still work in
the comments and pre-set replies of staff members, but filters no longer do: an
expression such as ``{{ ticket.title|upper }}`` now appears as typed. Check your
pre-set replies for filters before upgrading.

Comments posted by submitters are stored as typed, variables included.

HELPDESK_STAFF_VIEW_PROTECTOR applies to the REST API
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

The staff endpoints of the REST API (tickets, follow-ups, attachments and user
creation) now run ``HELPDESK_STAFF_VIEW_PROTECTOR`` like the other staff views,
and answer ``403`` when it returns a redirect. This includes clients that
authenticate with a token. If your function requires something these clients
cannot provide, such as a two-factor session, let them through explicitly, for
example based on ``request.path`` and the account they use. Nothing changes if
you do not define this setting.

Attachments can only be changed by the author of the follow-up
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Adding an attachment to an existing follow-up, changing it or deleting it is now
reserved to the author of that follow-up and to superusers, in
``/api/followups-attachments/`` and on the ticket page. Staff members can still
read every attachment of the tickets they can access. If an API client manages
attachments on follow-ups written by other users or received by e-mail, it needs
a superuser account.

Reopened tickets have dedicated notification templates
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Public updates that reopen a ticket now notify the submitter even without a
comment. Ticket updates and inbound e-mail replies that reopen a ticket use
``reopened_submitter``, ``reopened_owner`` and ``reopened_cc`` templates.
Later replies to an already reopened ticket use the normal update templates.
Existing notification preferences and ``HELPDESK_EMAIL_REOPEN_STATUSES`` still
apply.

The migration adds templates for the existing ten e-mail languages and
locale-less English fallbacks, without overwriting existing templates with
those names and locales. The new templates can be customized through the
admin. Rolling back the migration retains them to preserve customizations.

If you customized the ``updated_*`` templates, or have queues that use a
locale other than those ten, review or add the matching ``reopened_*``
templates after upgrading. Otherwise reopen e-mails use the default text, in
English for those other locales.

Reloading ``emailtemplate.json`` now matches templates by name and locale,
so existing merge templates and other unrelated templates retain their IDs
and contents. As before, loading the fixture refreshes the contents of the
matching default templates.

E-mail template names must now be unique for each locale, ignoring case. A
blank locale counts as no locale. If your database contains duplicates, the
migration keeps the oldest template under its name and renames the others by
appending ``(duplicate <id>)``. Their contents are kept, so you can review them
in the admin and delete those you do not need.

`2.6.3 <https://github.com/django-helpdesk/django-helpdesk/releases/tag/v2.6.3>`__
----------------------------------------------------------------------------------

Knowledge base category descriptions are optional
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Categories can now be created and edited without a description. Existing
descriptions are preserved. Apply the accompanying migration as part of
the normal upgrade process.

`2.6.2 <https://github.com/django-helpdesk/django-helpdesk/releases/tag/v2.6.2>`__
----------------------------------------------------------------------------------

Follow-up comments in HTML e-mails are escaped
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

HTML in a follow-up comment is now escaped in the HTML part of e-mail
notifications rather than rendered, so a submitter can no longer inject links
or markup into e-mails sent to staff. If your staff formatted comments with
HTML, the tags now appear as text in those e-mails.

Template variables in a comment, such as ``{{ ticket.title }}``, are now stored
as plain text instead of HTML-escaped, so a title like ``O'Brien & Sons`` no
longer shows as ``O&#x27;Brien &amp; Sons``. If your own code or an API client
displays ``FollowUp.comment`` as HTML, make sure it escapes it, as it already
had to for the text staff type.

Staff reports respect per-queue permissions
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

When ``HELPDESK_ENABLE_PER_QUEUE_STAFF_PERMISSION`` is enabled, staff
reports now include only queues the staff member is authorized to access.
Public submission alone no longer makes a queue visible in reports.
Ticket counts, customer statistics, and monthly report periods follow
the same restriction. Staff without accessible queues see empty reports.

`2.6.0 <https://github.com/django-helpdesk/django-helpdesk/releases/tag/v2.6.0>`__
----------------------------------------------------------------------------------

Public ticket listing API dates now use ISO 8601
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

This is a breaking change for consumers of ``PublicTicketListingSerializer``.
The ``created`` and ``due_date`` fields now return ISO 8601 timestamps, such as
``2026-09-24T12:00:00Z``, instead of translated relative strings such as
``2 days ago``. An unset ``due_date`` returns JSON ``null``.

If you consume this API, you will need to parse the ISO 8601 and render
human-readable dates in the user's language and timezone yourself,
using e.g. ``Intl.RelativeTimeFormat``.

`2.4.0 <https://github.com/django-helpdesk/django-helpdesk/releases/tag/v2.4.0>`__
----------------------------------------------------------------------------------

Form rendering no longer needs django-bootstrap4-form
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

``django-bootstrap4-form`` has been removed. It emitted Bootstrap 3 markup
(``form-group``, ``control-label``, ``has-error``, ``<div class="checkbox">``),
none of which exists in the Bootstrap 5 stylesheet this project ships, so the
affected fields had lost their spacing and their checkboxes and radios were
unstyled. Forms are now rendered by a template inside django-helpdesk itself.

Remove ``'bootstrap4form'`` from your ``INSTALLED_APPS``. Nothing else is
required, and the package can be uninstalled unless something else in your
project uses it.

If you have overridden ``user_settings.html``, ``edit_ticket.html`` or
``public_create_ticket_base.html``, replace ``{{ form|bootstrap4form }}`` with::

    {% load bootstrap5_form %}
    {% bootstrap5_form form %}

Optional integrations are no longer installed by default
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Two packages used to be installed with every copy of django-helpdesk even though
the project itself never imports them, and neither is needed for a default
install. They are now optional extras:

.. csv-table::
   :header: "Feature", "Install with", "Needed if you"
   :align: left
   :widths: auto

   "Celery mail polling", ``pip install django-helpdesk[celery]``, "schedule ``helpdesk.tasks`` instead of running
   ``get_email`` from cron"
   "Akismet spam check", ``pip install django-helpdesk[spam]``, "set ``AKISMET_API_KEY`` or ``TYPEPAD_ANTISPAM_API_KEY``"

If you would rather not work out which apply to you, ``pip install
django-helpdesk[all]`` restores exactly what earlier releases pulled in.

The Celery extra also brings ``django-celery-beat``, which that setup has always
required but which was never declared.

Neither of these breaks a running site on its own. ``helpdesk/urls.py`` already
imports ``helpdesk.tasks`` inside a ``try/except ImportError``, and
``text_is_spam()`` already treated a missing Akismet package as "not spam", so
an upgrade without the extras means the scheduled task is not registered and
submissions stop being spam checked, rather than anything raising.

``django-cleanup`` is deliberately not on this list. It activates as soon as it
is listed in ``INSTALLED_APPS``, which is what our own installation
instructions suggest, so making it optional would stop a documented
configuration from starting at all. It stays a hard dependency.
