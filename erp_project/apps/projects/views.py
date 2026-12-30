"""Projects Views"""
from django.shortcuts import render, redirect, get_object_or_404
from django.http import HttpResponseNotAllowed, JsonResponse
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods
from django.contrib.auth.decorators import login_required
from django.contrib.auth import get_user_model
from django.contrib import messages
from django.core.exceptions import ValidationError
from django.views.generic import ListView, CreateView, UpdateView, DetailView, FormView
from django.urls import reverse, reverse_lazy
from django.db.models import Q, Sum, Count, Value, Prefetch
from django.db.models.fields import DecimalField
from django.db.models.functions import Coalesce
from django.utils import timezone
from datetime import date, timedelta
from decimal import Decimal
from .models import (
    Project,
    Task,
    ProjectExpense,
    ProjectGatepass,
    ProjectPublicUpload,
    ProjectItemLine,
    ProjectItemDelivery,
)
from .forms import ProjectForm, ProjectTaskCreateForm, TaskForm, ProjectExpenseForm, ProjectGatepassForm, ProjectItemDeliveryForm, ProjectItemReturnForm
from .gatepass_alerts import pick_display_gatepass
from .item_delivery import (
    deliver_items_to_project,
    delivery_note_lines_for_record,
    project_delivery_display_rows,
    project_delivery_history_rows,
    project_delivery_summary_groups,
    project_has_delivery_history,
    project_inventory_spend_total,
    project_item_delivered_qty,
    project_item_remaining_qty,
    project_item_returnable_qty,
    project_item_activity_timeline,
    project_return_history_rows,
    return_items_from_project,
    return_serial_unit_from_project,
)
from .labour_utils import project_labour_summary
from apps.core.mixins import PermissionRequiredMixin, CreatePermissionMixin, UpdatePermissionMixin
from apps.core.notification_utils import notify_if_new_assignee, notify_user
from apps.core.utils import PermissionChecker

User = get_user_model()


class ProjectListView(PermissionRequiredMixin, ListView):
    model = Project
    template_name = 'projects/project_list.html'
    context_object_name = 'projects'
    module_name = 'projects'
    permission_type = 'view'
    
    def get_queryset(self):
        queryset = Project.objects.filter(is_active=True).select_related('customer', 'manager', 'created_by')
        from apps.core.visibility import filter_projects_for_user

        queryset = filter_projects_for_user(queryset, self.request.user)
        search = self.request.GET.get('search')
        if search:
            queryset = queryset.filter(Q(name__icontains=search) | Q(project_code__icontains=search))
        status = self.request.GET.get('status')
        if status == 'completion_pending':
            queryset = queryset.filter(edit_approval_status='pending')
        elif status == 'conversion_pending':
            queryset = queryset.filter(
                status='draft',
                conversion_approval_status='pending',
            )
        elif status == 'operation_access_pending':
            queryset = queryset.filter(operation_access_status='pending')
        elif status:
            queryset = queryset.filter(status=status)
        from .project_list_metrics import annotate_project_list_queryset

        return annotate_project_list_queryset(queryset).order_by('-created_at', '-pk')

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        from .project_list_metrics import enrich_projects_for_list

        enrich_projects_for_list(list(context['projects']))
        context['title'] = 'Projects'
        context['status_choices'] = Project.STATUS_CHOICES
        context['can_create'] = self.request.user.is_superuser or PermissionChecker.has_permission(self.request.user, 'projects', 'create')
        context['can_edit'] = self.request.user.is_superuser or PermissionChecker.has_permission(self.request.user, 'projects', 'edit')

        from .approval_rules import (
            pending_completion_projects_for_user,
            pending_conversion_projects_for_user,
            pending_operation_access_projects_for_user,
            user_is_project_completion_approver,
            user_is_project_conversion_approver,
            user_is_project_operation_access_approver,
        )

        pending_completion = pending_completion_projects_for_user(self.request.user)
        context['pending_completion_projects'] = pending_completion
        context['pending_completion_count'] = len(pending_completion)
        context['is_project_completion_approver'] = user_is_project_completion_approver(self.request.user)

        pending_conversion = pending_conversion_projects_for_user(self.request.user)
        context['pending_conversion_projects'] = pending_conversion
        context['pending_conversion_count'] = len(pending_conversion)
        context['is_project_conversion_approver'] = user_is_project_conversion_approver(self.request.user)

        pending_operation = pending_operation_access_projects_for_user(self.request.user)
        context['pending_operation_access_projects'] = pending_operation
        context['pending_operation_access_count'] = len(pending_operation)
        context['is_project_operation_access_approver'] = user_is_project_operation_access_approver(
            self.request.user
        )

        context['status_filter_choices'] = list(Project.STATUS_CHOICES) + [
            ('conversion_pending', 'Pending conversion approval'),
            ('completion_pending', 'Pending completion approval'),
            ('operation_access_pending', 'Pending operation access'),
        ]

        from apps.core.visibility import filter_projects_for_user

        all_projects = filter_projects_for_user(
            Project.objects.filter(is_active=True), self.request.user
        )
        context['total_projects'] = all_projects.count()
        context['in_progress_projects'] = all_projects.filter(status='in_progress').count()
        context['completed_projects'] = all_projects.filter(status='completed').count()

        return context


@never_cache
@require_http_methods(['GET', 'POST'])
def public_project_upload(request):
    """
    Public (no login): select a project and attach many files or camera photos.
    Files appear on the project overview page for staff.
    """
    project_qs = Project.objects.filter(is_active=True).order_by('project_code', 'name')

    if request.method == 'POST':
        raw_pid = request.POST.get('project')
        note = (request.POST.get('note') or '').strip()[:500]
        if not raw_pid or not str(raw_pid).isdigit():
            messages.error(request, 'Please select a project.')
            return render(
                request,
                'projects/public_upload_form.html',
                {'projects': project_qs, 'posted_note': note},
                status=400,
            )
        project = Project.objects.filter(pk=int(raw_pid), is_active=True).first()
        if not project:
            messages.error(request, 'Invalid project.')
            return render(
                request,
                'projects/public_upload_form.html',
                {'projects': project_qs, 'posted_note': note},
                status=400,
            )
        files = request.FILES.getlist('files')
        if not files:
            messages.error(request, 'Please add at least one file or photo.')
            return render(
                request,
                'projects/public_upload_form.html',
                {
                    'projects': project_qs,
                    'selected_project_id': project.pk,
                    'posted_note': note,
                },
                status=400,
            )
        created = 0
        for f in files:
            if not f.name:
                continue
            ProjectPublicUpload.objects.create(
                project=project,
                file=f,
                original_filename=(getattr(f, 'name', '') or '')[:255],
                note=note,
            )
            created += 1
        if created == 0:
            messages.error(request, 'No files were saved. Try again.')
            return render(
                request,
                'projects/public_upload_form.html',
                {
                    'projects': project_qs,
                    'selected_project_id': project.pk,
                    'posted_note': note,
                },
                status=400,
            )
        messages.success(
            request,
            f'Thank you. {created} file(s) were uploaded to {project.project_code} — {project.name}.',
        )
        return redirect('projects:public_upload')

    return render(
        request,
        'projects/public_upload_form.html',
        {'projects': project_qs},
    )


@never_cache
@require_http_methods(['GET', 'POST'])
def public_project_item_request(request):
    """
    Public (no login): pick a project, select inventory items and quantities, submit a request.
    Lines appear on the project Items table; staff deliver with the check action.
    """
    from .public_item_request import (
        build_public_item_catalog,
        create_public_project_item_request,
        parse_public_item_request_post,
    )

    project_qs = Project.objects.filter(is_active=True).exclude(status='cancelled').order_by(
        'project_code', 'name'
    )
    selected_project = None
    catalog = []
    raw_pid = (request.POST.get('project') or request.GET.get('project') or '').strip()
    if raw_pid.isdigit():
        selected_project = Project.objects.filter(pk=int(raw_pid), is_active=True).exclude(
            status='cancelled'
        ).first()

    if request.method == 'POST' and request.POST.get('submit_request') == '1':
        requester_name = (request.POST.get('requester_name') or '').strip()[:120]
        note = (request.POST.get('note') or '').strip()[:500]
        if not selected_project:
            messages.error(request, 'Please select a project.')
            return render(
                request,
                'projects/public_item_request_form.html',
                {'projects': project_qs, 'posted_requester_name': requester_name, 'posted_note': note},
                status=400,
            )
        try:
            lines = parse_public_item_request_post(request.POST, project=selected_project)
            cr = create_public_project_item_request(
                selected_project,
                lines,
                requester_name=requester_name,
                note=note,
            )
        except ValidationError as exc:
            messages.error(request, exc.messages[0] if exc.messages else str(exc))
            catalog = build_public_item_catalog(selected_project)
            return render(
                request,
                'projects/public_item_request_form.html',
                {
                    'projects': project_qs,
                    'selected_project': selected_project,
                    'catalog': catalog,
                    'posted_requester_name': requester_name,
                    'posted_note': note,
                },
                status=400,
            )
        messages.success(
            request,
            f'Thank you. Request {cr.request_number} was sent for '
            f'{selected_project.project_code} — {selected_project.name}. '
            'The site team will deliver items to the project.',
        )
        return redirect(f"{reverse('projects:public_item_request')}?project={selected_project.pk}")

    if selected_project:
        catalog = build_public_item_catalog(selected_project)

    return render(
        request,
        'projects/public_item_request_form.html',
        {
            'projects': project_qs,
            'selected_project': selected_project,
            'catalog': catalog,
        },
    )


class TaskListView(PermissionRequiredMixin, ListView):
    """All tasks across projects with filters."""
    model = Task
    template_name = 'projects/task_list.html'
    context_object_name = 'tasks'
    module_name = 'projects'
    permission_type = 'view'
    paginate_by = 30

    def get_paginate_by(self, queryset):
        if self.request.GET.get('view') == 'kanban':
            return None
        return self.paginate_by

    def get_queryset(self):
        qs = Task.objects.filter(is_active=True).select_related(
            'project', 'customer', 'assigned_to', 'assigned_to__employee_profile'
        ).order_by(
            'due_date', 'start_date', 'project__project_code', 'customer__customer_number', 'name'
        )
        search = self.request.GET.get('search')
        if search:
            qs = qs.filter(
                Q(name__icontains=search)
                | Q(project__name__icontains=search)
                | Q(project__project_code__icontains=search)
                | Q(customer__name__icontains=search)
                | Q(customer__customer_number__icontains=search)
            )
        status = self.request.GET.get('status')
        if status:
            qs = qs.filter(status=status)
        project_id = self.request.GET.get('project')
        if project_id:
            qs = qs.filter(project_id=project_id)
        customer_id = self.request.GET.get('customer')
        if customer_id:
            qs = qs.filter(customer_id=customer_id)
        assigned = self.request.GET.get('assigned_to')
        if assigned:
            qs = qs.filter(assigned_to_id=assigned)
        return qs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['title'] = 'All Tasks'
        context['status_choices'] = Task.STATUS_CHOICES
        context['project_filter_list'] = Project.objects.filter(is_active=True).order_by('project_code')
        from django.contrib.auth import get_user_model

        User = get_user_model()
        context['assignable_users'] = User.objects.filter(is_active=True).select_related(
            'employee_profile'
        ).order_by('first_name', 'last_name', 'username')
        context['can_edit'] = self.request.user.is_superuser or PermissionChecker.has_permission(
            self.request.user, 'projects', 'edit'
        )
        context['view_mode'] = self.request.GET.get('view', 'list')
        q = self.request.GET.copy()
        q.pop('view', None)
        list_q = q.copy()
        list_q['view'] = 'list'
        kanban_q = q.copy()
        kanban_q['view'] = 'kanban'
        context['task_list_url_list'] = '?' + list_q.urlencode()
        context['task_list_url_kanban'] = '?' + kanban_q.urlencode()
        if context['view_mode'] == 'kanban':
            qs = self.get_queryset()
            context['tasks_kanban_pending'] = list(qs.filter(status='pending'))
            context['tasks_kanban_progress'] = list(qs.filter(status='in_progress'))
            context['tasks_kanban_done'] = list(qs.filter(status='completed'))
        return context


def _task_edit_locked(task):
    """True when task belongs to a project with operations locked."""
    if not task.project_id:
        return False
    from .operation_access import project_operations_locked
    return project_operations_locked(task.project)


class TaskDetailView(PermissionRequiredMixin, DetailView):
    model = Task
    template_name = 'projects/task_detail.html'
    context_object_name = 'task'
    module_name = 'projects'
    permission_type = 'view'

    def get_queryset(self):
        return Task.objects.select_related(
            'project', 'customer', 'assigned_to', 'assigned_to__employee_profile',
        )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['title'] = self.object.name
        context['can_edit'] = (
            (self.request.user.is_superuser or PermissionChecker.has_permission(
                self.request.user, 'projects', 'edit',
            ))
            and not _task_edit_locked(self.object)
        )
        context['status_choices'] = Task.STATUS_CHOICES
        return context


def _project_picker_label(project):
    return f'{project.project_code} — {project.name}'


@login_required
def project_picker_search(request):
    """JSON search for project Select2 pickers (tasks, etc.)."""
    if not (
        request.user.is_superuser
        or PermissionChecker.has_permission(request.user, 'projects', 'view')
        or PermissionChecker.has_permission(request.user, 'projects', 'create')
        or PermissionChecker.has_permission(request.user, 'projects', 'edit')
        or PermissionChecker.has_permission(request.user, 'purchase', 'view')
        or PermissionChecker.has_permission(request.user, 'purchase', 'create')
        or PermissionChecker.has_permission(request.user, 'purchase', 'edit')
        or PermissionChecker.has_permission(request.user, 'inventory', 'view')
        or PermissionChecker.has_permission(request.user, 'inventory', 'create')
        or PermissionChecker.has_permission(request.user, 'inventory', 'edit')
        or PermissionChecker.has_permission(request.user, 'hr', 'view')
        or PermissionChecker.has_permission(request.user, 'hr', 'create')
        or PermissionChecker.has_permission(request.user, 'hr', 'edit')
    ):
        return JsonResponse({'results': []}, status=403)

    q = (request.GET.get('q') or request.GET.get('term') or '').strip()
    selected_raw = (request.GET.get('selected') or '').strip()
    selected_ids = [int(x) for x in selected_raw.split(',') if x.isdigit()]

    qs = Project.objects.filter(is_active=True).exclude(
        status__in=['draft', 'cancelled']
    ).select_related('customer').order_by('-project_code')
    if q:
        qs = qs.filter(
            Q(project_code__icontains=q)
            | Q(name__icontains=q)
            | Q(customer__name__icontains=q)
            | Q(customer__company__icontains=q)
        )

    results = []
    seen = set()
    if selected_ids:
        for project in Project.objects.filter(pk__in=selected_ids).select_related('customer'):
            results.append({'id': project.pk, 'text': _project_picker_label(project)})
            seen.add(project.pk)

    for project in qs[:50]:
        if project.pk in seen:
            continue
        results.append({'id': project.pk, 'text': _project_picker_label(project)})
        seen.add(project.pk)

    return JsonResponse({'results': results})


class TaskCreateView(CreatePermissionMixin, CreateView):
    model = Task
    form_class = TaskForm
    template_name = 'projects/task_form.html'
    module_name = 'projects'

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        project_id = self.request.GET.get('project')
        customer_id = self.request.GET.get('customer')
        if project_id:
            kwargs['project'] = get_object_or_404(Project, pk=project_id, is_active=True)
        elif customer_id:
            from apps.crm.models import Customer
            kwargs['customer'] = get_object_or_404(Customer, pk=customer_id, is_active=True)
        return kwargs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['title'] = 'Create Task'
        return context

    def form_valid(self, form):
        messages.success(self.request, f'Task {form.instance.name} created.')
        response = super().form_valid(form)
        task = self.object
        if task.assigned_to_id:
            link = reverse('projects:task_detail', kwargs={'pk': task.pk})
            notify_if_new_assignee(
                task.assigned_to,
                self.request.user,
                f'Task assigned: {task.name}',
                task.context_code,
                link,
            )
        return response

    def get_success_url(self):
        return reverse('projects:task_detail', kwargs={'pk': self.object.pk})


class TaskUpdateView(UpdatePermissionMixin, UpdateView):
    model = Task
    form_class = TaskForm
    template_name = 'projects/task_form.html'
    module_name = 'projects'

    def get_queryset(self):
        return Task.objects.select_related('project', 'customer')

    def dispatch(self, request, *args, **kwargs):
        self.object = self.get_object()
        if _task_edit_locked(self.object):
            messages.error(
                request,
                'This project is locked until a linked invoice is paid or update access is approved.',
            )
            return redirect('projects:task_detail', pk=self.object.pk)
        return super().dispatch(request, *args, **kwargs)

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        if self.object.project_id:
            kwargs['project'] = self.object.project
        elif self.object.customer_id:
            kwargs['customer'] = self.object.customer
        return kwargs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['title'] = f'Edit Task: {self.object.name}'
        return context

    def form_valid(self, form):
        prev_assignee_id = Task.objects.filter(pk=self.object.pk).values_list(
            'assigned_to_id', flat=True,
        ).first()
        messages.success(self.request, f'Task {form.instance.name} updated.')
        response = super().form_valid(form)
        task = self.object
        if task.assigned_to_id and task.assigned_to_id != prev_assignee_id:
            link = reverse('projects:task_detail', kwargs={'pk': task.pk})
            notify_if_new_assignee(
                task.assigned_to,
                self.request.user,
                f'Task assigned: {task.name}',
                task.context_code,
                link,
            )
        return response

    def get_success_url(self):
        return reverse('projects:task_detail', kwargs={'pk': self.object.pk})


class ProjectCreateView(CreatePermissionMixin, CreateView):
    model = Project
    form_class = ProjectForm
    template_name = 'projects/project_form.html'
    success_url = reverse_lazy('projects:project_list')
    module_name = 'projects'

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs['user'] = self.request.user
        return kwargs
    
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['title'] = 'Create Project'
        return context
    
    def form_valid(self, form):
        messages.success(self.request, f'Project {form.instance.name} created.')
        response = super().form_valid(form)
        project = self.object
        link = reverse('projects:project_detail', kwargs={'pk': project.pk})
        creator = self.request.user
        seen = set()
        recipients = []
        if project.manager_id:
            recipients.append(project.manager)
        recipients.extend(list(project.members.all()))
        recipients.extend(list(project.technicians.all()))
        for u in recipients:
            if not u or u.pk in seen:
                continue
            seen.add(u.pk)
            notify_if_new_assignee(
                u,
                creator,
                f'Project: {project.project_code}',
                f'You were added to {project.name}.',
                link,
            )
        return response


class ProjectUpdateView(UpdatePermissionMixin, UpdateView):
    model = Project
    form_class = ProjectForm
    template_name = 'projects/project_form.html'
    success_url = reverse_lazy('projects:project_list')
    module_name = 'projects'

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs['user'] = self.request.user
        return kwargs

    def get_queryset(self):
        from apps.core.visibility import filter_projects_for_user

        return filter_projects_for_user(Project.objects.filter(is_active=True), self.request.user)

    def dispatch(self, request, *args, **kwargs):
        from .conversion_approval import project_awaiting_conversion_approval
        from .operation_access import project_operations_locked

        project = self.get_object()
        if project_awaiting_conversion_approval(project):
            messages.error(
                request,
                'This project is locked until conversion from quotation is approved.',
            )
            return redirect('projects:project_detail', pk=project.pk)
        if project_operations_locked(project):
            messages.error(
                request,
                'This project is locked. Create and pay a linked invoice, or request operation access approval.',
            )
            return redirect('projects:project_detail', pk=project.pk)
        return super().dispatch(request, *args, **kwargs)

    def _edit_focus(self):
        raw = self.request.GET.get('focus') or self.request.POST.get('_edit_focus') or ''
        focus = raw.strip().lower()
        if focus in ('team', 'members', 'technicians'):
            return focus
        return ''

    def get_form_class(self):
        if self._edit_focus():
            from .forms import ProjectTeamForm
            return ProjectTeamForm
        return ProjectForm

    def form_valid(self, form):
        focus = self._edit_focus()
        if focus:
            project = self.get_object()
            if focus in ('team', 'members'):
                project.members.set(form.cleaned_data.get('members') or [])
            if focus in ('team', 'technicians'):
                project.technicians.set(form.cleaned_data.get('technicians') or [])
            messages.success(self.request, 'Team updated successfully.')
            return redirect('projects:project_detail', pk=project.pk)

        from .conversion_approval import project_awaiting_conversion_approval

        prior = Project.objects.filter(pk=self.object.pk).values(
            'status', 'edit_approval_status', 'conversion_approval_status'
        ).first() or {}
        if project_awaiting_conversion_approval(self.object):
            attempted = form.cleaned_data.get('status')
            if attempted and attempted != 'draft':
                messages.error(
                    self.request,
                    'Project status cannot change until conversion from quotation is approved. '
                    'Use Approve conversion on the project page.',
                )
                return redirect('projects:project_detail', pk=self.object.pk)
            form.cleaned_data['status'] = 'draft'

        # form.is_valid() already mutates self.object.status from POST data — read DB for original
        old_status = prior.get('status') or form.initial.get('status')
        prior_edit_approval = prior.get('edit_approval_status') or 'none'
        new_status = form.cleaned_data['status']
        completion_requested = new_status == 'completed' and old_status != 'completed'

        from .completion_approval import (
            clear_project_completion_approval,
            completion_approval_required,
            queue_project_completion_approval,
        )

        needs_completion_approval = (
            completion_requested and completion_approval_required(self.request.user, self.object)
        )

        if needs_completion_approval:
            form.instance.status = old_status
        elif completion_requested:
            clear_project_completion_approval(form.instance)
        elif new_status != 'completed' and prior_edit_approval in ('pending', 'rejected'):
            clear_project_completion_approval(form.instance)

        self.object = form.save(commit=False)
        self.object.save()
        form.save_m2m()

        if needs_completion_approval:
            note = (form.cleaned_data.get('completion_note') or '').strip()
            queue_project_completion_approval(self.request.user, self.object, note=note)
            messages.info(
                self.request,
                'Completion request submitted for approval. Status will update to Completed once approved.',
            )
        else:
            messages.success(self.request, 'Project saved successfully.')
        return redirect(self.get_success_url())

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        focus = self._edit_focus()
        context['project_edit_focus'] = focus
        if focus == 'members':
            context['title'] = f'Add team members — {self.object.project_code}'
        elif focus == 'technicians':
            context['title'] = f'Add technicians — {self.object.project_code}'
        elif focus == 'team':
            context['title'] = f'Edit team — {self.object.project_code}'
        else:
            context['title'] = f'Edit Project: {self.object.name}'
        return context


@login_required
def project_approve_completion(request, pk):
    if request.method != 'POST':
        return HttpResponseNotAllowed(['POST'])
    project = get_object_or_404(Project, pk=pk, is_active=True)
    from .approval_rules import user_can_approve_project_completion

    if not user_can_approve_project_completion(request.user, project):
        messages.error(request, 'Permission denied.')
        return redirect('projects:project_detail', pk=pk)
    if project.edit_approval_status != 'pending':
        messages.warning(request, 'This project does not have a pending completion request.')
        return redirect('projects:project_detail', pk=pk)

    submitter = project.edit_approval_submitted_by
    project.status = 'completed'
    project.edit_approval_status = 'none'
    project.edit_approval_submitted_at = None
    project.edit_approval_submitted_by_id = None
    project.edit_approval_rejection_reason = ''
    project.edit_approval_submission_note = ''
    project.save(
        update_fields=[
            'status',
            'edit_approval_status',
            'edit_approval_submitted_at',
            'edit_approval_submitted_by',
            'edit_approval_rejection_reason',
            'edit_approval_submission_note',
            'updated_at',
        ]
    )
    from apps.settings_app.models import ApprovalAuditLog
    from .project_approval_notifications import notify_submitter_project_completion_approved

    ApprovalAuditLog.objects.create(
        module='project',
        reference=project.project_code,
        approver=request.user,
        action='approve',
        comment='Project completion approved',
    )
    if submitter:
        notify_submitter_project_completion_approved(
            project, approver=request.user, submitter=submitter
        )
    messages.success(request, f'{project.project_code} marked as Completed.')
    from apps.core.visibility import user_can_access_project

    if user_can_access_project(request.user, project):
        return redirect('projects:project_detail', pk=pk)
    return redirect('projects:project_list')


@login_required
def project_reject_completion(request, pk):
    if request.method != 'POST':
        return HttpResponseNotAllowed(['POST'])
    project = get_object_or_404(Project, pk=pk, is_active=True)
    from .approval_rules import user_can_approve_project_completion

    if not user_can_approve_project_completion(request.user, project):
        messages.error(request, 'Permission denied.')
        return redirect('projects:project_detail', pk=pk)
    if project.edit_approval_status != 'pending':
        messages.warning(request, 'This project does not have a pending completion request.')
        return redirect('projects:project_detail', pk=pk)

    comment = (request.POST.get('comment') or '').strip()
    submitter = project.edit_approval_submitted_by
    project.edit_approval_status = 'rejected'
    project.edit_approval_rejection_reason = comment[:2000]
    project.save(update_fields=['edit_approval_status', 'edit_approval_rejection_reason', 'updated_at'])
    from apps.settings_app.models import ApprovalAuditLog
    from .project_approval_notifications import notify_submitter_project_completion_rejected

    ApprovalAuditLog.objects.create(
        module='project',
        reference=project.project_code,
        approver=request.user,
        action='reject',
        comment=comment or 'Project completion rejected',
    )
    if submitter:
        notify_submitter_project_completion_rejected(
            project,
            approver=request.user,
            submitter=submitter,
            comment=comment,
        )
    messages.warning(request, f'Completion request for {project.project_code} was rejected.')
    from apps.core.visibility import user_can_access_project

    if user_can_access_project(request.user, project):
        return redirect('projects:project_detail', pk=pk)
    return redirect('projects:project_list')


@login_required
def project_approve_conversion(request, pk):
    if request.method != 'POST':
        return HttpResponseNotAllowed(['POST'])
    project = get_object_or_404(Project, pk=pk, is_active=True)
    from .approval_rules import user_can_approve_project_conversion

    if not user_can_approve_project_conversion(request.user, project):
        messages.error(request, 'Permission denied.')
        return redirect('projects:project_detail', pk=pk)

    submitter = project.conversion_approval_submitted_by
    from .conversion_approval import approve_project_conversion
    from apps.settings_app.models import ApprovalAuditLog
    from .project_approval_notifications import notify_submitter_project_conversion_approved

    approve_project_conversion(project)
    ApprovalAuditLog.objects.create(
        module='project_conversion',
        reference=project.project_code,
        approver=request.user,
        action='approve',
        comment='Project conversion from estimate approved',
    )
    if submitter:
        notify_submitter_project_conversion_approved(
            project, approver=request.user, submitter=submitter
        )
    messages.success(
        request,
        f'{project.project_code} approved — project is now Planning.',
    )
    return redirect('projects:project_detail', pk=pk)


@login_required
def project_reject_conversion(request, pk):
    if request.method != 'POST':
        return HttpResponseNotAllowed(['POST'])
    project = get_object_or_404(Project, pk=pk, is_active=True)
    from .approval_rules import user_can_approve_project_conversion

    if not user_can_approve_project_conversion(request.user, project):
        messages.error(request, 'Permission denied.')
        return redirect('projects:project_detail', pk=pk)

    submitter = project.conversion_approval_submitted_by
    from .conversion_approval import reject_project_conversion
    from apps.settings_app.models import ApprovalAuditLog
    from .project_approval_notifications import notify_submitter_project_conversion_rejected

    comment = (request.POST.get('comment') or '').strip()
    reject_project_conversion(project, comment=comment)
    ApprovalAuditLog.objects.create(
        module='project_conversion',
        reference=project.project_code,
        approver=request.user,
        action='reject',
        comment=comment or 'Project conversion rejected',
    )
    if submitter:
        notify_submitter_project_conversion_rejected(
            project, approver=request.user, submitter=submitter
        )
    messages.warning(
        request,
        f'Conversion for {project.project_code} was rejected. The quotation can be converted again after updating the customer if needed.',
    )
    return redirect('projects:project_detail', pk=pk)


@login_required
def project_request_operation_access(request, pk):
    """Request permission to update a locked estimate-sourced project."""
    if request.method != 'POST':
        return HttpResponseNotAllowed(['POST'])

    project = get_object_or_404(Project, pk=pk, is_active=True)
    from .approval_rules import user_can_request_project_operation_access

    if not user_can_request_project_operation_access(request.user, project):
        messages.error(request, 'You cannot request operation access for this project.')
        return redirect('projects:project_detail', pk=pk)

    from .operation_access import queue_project_operation_access_request

    queue_project_operation_access_request(request.user, project)
    messages.info(
        request,
        'Operation access request submitted. An approver must approve before you can '
        'deliver items, add tasks, or edit this project.',
    )
    return redirect('projects:project_detail', pk=pk)


@login_required
def project_approve_operation_access(request, pk):
    if request.method != 'POST':
        return HttpResponseNotAllowed(['POST'])
    project = get_object_or_404(Project, pk=pk, is_active=True)
    from .approval_rules import user_can_approve_project_operation_access

    if not user_can_approve_project_operation_access(request.user, project):
        messages.error(request, 'Permission denied.')
        return redirect('projects:project_detail', pk=pk)

    submitter = project.operation_access_submitted_by
    from .operation_access import approve_project_operation_access
    from apps.settings_app.models import ApprovalAuditLog
    from .project_approval_notifications import notify_submitter_project_operation_access_approved

    approve_project_operation_access(project)
    ApprovalAuditLog.objects.create(
        module='project_operation_access',
        reference=project.project_code,
        approver=request.user,
        action='approve',
        comment='Project operation access approved',
    )
    if submitter:
        notify_submitter_project_operation_access_approved(
            project, approver=request.user, submitter=submitter
        )
    messages.success(
        request,
        f'{project.project_code} — update access approved. The project page is now active.',
    )
    return redirect('projects:project_detail', pk=pk)


@login_required
def project_reject_operation_access(request, pk):
    if request.method != 'POST':
        return HttpResponseNotAllowed(['POST'])
    project = get_object_or_404(Project, pk=pk, is_active=True)
    from .approval_rules import user_can_approve_project_operation_access

    if not user_can_approve_project_operation_access(request.user, project):
        messages.error(request, 'Permission denied.')
        return redirect('projects:project_detail', pk=pk)

    submitter = project.operation_access_submitted_by
    comment = (request.POST.get('comment') or '').strip()
    from .operation_access import reject_project_operation_access
    from apps.settings_app.models import ApprovalAuditLog
    from .project_approval_notifications import notify_submitter_project_operation_access_rejected

    reject_project_operation_access(project, comment=comment)
    ApprovalAuditLog.objects.create(
        module='project_operation_access',
        reference=project.project_code,
        approver=request.user,
        action='reject',
        comment=comment or 'Project operation access rejected',
    )
    if submitter:
        notify_submitter_project_operation_access_rejected(
            project, approver=request.user, submitter=submitter, comment=comment
        )
    messages.warning(request, f'Operation access for {project.project_code} was rejected.')
    return redirect('projects:project_detail', pk=pk)


@login_required
def project_request_completion(request, pk):
    """Submit a completion request from the project detail page (no edit form required)."""
    if request.method != 'POST':
        return HttpResponseNotAllowed(['POST'])

    project = get_object_or_404(Project, pk=pk, is_active=True)
    if not project.allows_edit_by(request.user):
        messages.error(request, 'Permission denied.')
        return redirect('projects:project_detail', pk=pk)

    if project.status == 'completed':
        messages.info(request, f'{project.project_code} is already Completed.')
        return redirect('projects:project_detail', pk=pk)

    if project.edit_approval_status == 'pending':
        messages.warning(request, 'Completion is already pending approval.')
        return redirect('projects:project_detail', pk=pk)

    from .conversion_approval import project_awaiting_conversion_approval

    if project_awaiting_conversion_approval(project):
        messages.warning(
            request,
            'Approve the quotation conversion first before requesting completion.',
        )
        return redirect('projects:project_detail', pk=pk)

    from .completion_approval import queue_project_completion_approval

    note = (request.POST.get('completion_note') or '').strip()
    queue_project_completion_approval(request.user, project, note=note)
    messages.info(
        request,
        'Completion request submitted. The project approver must click '
        'Approve completion before status changes to Completed.',
    )
    return redirect('projects:project_detail', pk=pk)


class ProjectDetailView(PermissionRequiredMixin, DetailView):
    model = Project
    template_name = 'projects/project_detail.html'
    context_object_name = 'project'
    module_name = 'projects'
    permission_type = 'view'

    def _base_queryset(self):
        from apps.sales.models import Estimate

        item_line_qs = ProjectItemLine.objects.select_related(
            'inventory_item', 'source_estimate'
        ).order_by(
            'sort_order', 'id'
        )
        estimate_qs = Estimate.objects.filter(is_active=True).order_by('-date', '-pk')
        return Project.objects.filter(is_active=True).select_related(
            'customer', 'manager', 'created_by',
            'conversion_approval_submitted_by',
            'edit_approval_submitted_by',
            'operation_access_submitted_by',
            'expense_account', 'revenue_account',
        ).prefetch_related(
            Prefetch(
                'members',
                queryset=User.objects.select_related(
                    'employee_profile',
                    'employee_profile__designation',
                    'employee_profile__department',
                ).order_by('first_name', 'last_name', 'username'),
            ),
            Prefetch(
                'technicians',
                queryset=User.objects.select_related(
                    'employee_profile',
                    'employee_profile__designation',
                    'employee_profile__department',
                ).order_by('first_name', 'last_name', 'username'),
            ),
            'gatepasses',
            'public_uploads',
            Prefetch('item_lines', queryset=item_line_qs),
            Prefetch('estimates', queryset=estimate_qs),
        )

    def get_queryset(self):
        from apps.core.visibility import filter_projects_for_user

        return filter_projects_for_user(self._base_queryset(), self.request.user)

    def get_object(self, queryset=None):
        from django.http import Http404
        from apps.core.visibility import user_can_access_project

        pk = self.kwargs.get('pk')
        if queryset is None:
            queryset = self.get_queryset()
        obj = queryset.filter(pk=pk).first()
        if obj is not None:
            return obj
        project = self._base_queryset().filter(pk=pk).first()
        if not project or not user_can_access_project(self.request.user, project):
            raise Http404('No project found matching the query')
        return project

    def get_context_data(self, **kwargs):
        from apps.projects.member_roles import get_project_source_estimate

        context = super().get_context_data(**kwargs)
        context['title'] = f'Project: {self.object.name}'
        source_estimate = get_project_source_estimate(self.object)
        context['source_estimate'] = source_estimate
        linked_estimates = list(
            self.object.estimates.filter(is_active=True).order_by('date', 'pk')
        )
        context['linked_estimates'] = linked_estimates
        if source_estimate:
            name = self.object.name or ''
            suffix = ''
            for prefix in (
                f'{source_estimate.display_estimate_number} — ',
                f'{source_estimate.estimate_number} — ',
            ):
                if name.startswith(prefix):
                    suffix = name[len(prefix):]
                    break
            if not suffix and ' — ' in name:
                suffix = name.split(' — ', 1)[1]
            context['project_title_suffix'] = suffix
        context['tasks'] = self.object.tasks.filter(is_active=True).select_related(
            'assigned_to', 'assigned_to__employee_profile'
        )
        from apps.projects.item_delivery import sync_zero_project_item_line_prices

        sync_zero_project_item_line_prices(self.object)
        item_lines = list(
            ProjectItemLine.objects.filter(project=self.object)
            .select_related('inventory_item', 'source_estimate')
            .order_by('sort_order', 'id')
        )
        from apps.inventory.models import Item

        for line in item_lines:
            if line.inventory_item_id:
                item = line.inventory_item
                normalized_qty = Item.normalize_quantity(item, line.quantity)
                if normalized_qty != line.quantity:
                    rate = line.rate or line.unit_price or Decimal('0')
                    ProjectItemLine.objects.filter(pk=line.pk).update(
                        quantity=normalized_qty,
                        line_net=(normalized_qty * rate).quantize(Decimal('0.01')),
                    )
                    line.quantity = normalized_qty
                    line.line_net = (normalized_qty * rate).quantize(Decimal('0.01'))
                delivered = project_item_delivered_qty(self.object, item)
                remaining = project_item_remaining_qty(self.object, item) or Decimal('0')
                returnable = project_item_returnable_qty(self.object, item)
                line.delivered_qty = delivered
                line.remaining_qty = remaining
                line.returnable_qty = returnable
                line.max_deliver_qty = min(remaining, line.quantity)
                line.max_return_qty = min(returnable, line.quantity)
                line.track_by_serial = item.track_by_serial
                line.requires_whole_quantity = item.requires_whole_quantity()
                gn = (line.group_name or '').strip()
                line.from_consumable_request = gn.startswith('Consumable —')
            else:
                line.delivered_qty = None
                line.remaining_qty = None
                line.returnable_qty = None
                line.max_deliver_qty = None
                line.max_return_qty = None
                line.track_by_serial = False
                line.requires_whole_quantity = False
                line.from_consumable_request = False
        context['project_item_lines'] = item_lines
        context['public_item_request_url'] = reverse('projects:public_item_request')
        from .project_item_sections import build_project_item_sections

        sections = build_project_item_sections(item_lines)
        context['project_item_sections'] = sections
        if sections:
            context['project_items_grand_net'] = sum(s['subtotal_net'] for s in sections)
            context['project_items_grand_vat'] = sum(s['subtotal_vat'] for s in sections)
            context['project_items_grand_incl_vat'] = (
                context['project_items_grand_net'] + context['project_items_grand_vat']
            )
        if 'task_form' not in context:
            context['task_form'] = ProjectTaskCreateForm()

        can_edit_gp = self.request.user.is_superuser or PermissionChecker.has_permission(
            self.request.user, 'projects', 'edit'
        )
        if 'gatepass_form' in kwargs:
            context['gatepass_form'] = kwargs['gatepass_form']
            context['editing_gatepass_pk'] = kwargs.get('editing_gatepass_pk')
        else:
            edit_pk = self.request.GET.get('edit_gatepass')
            gp_edit = None
            if edit_pk and str(edit_pk).isdigit() and can_edit_gp:
                gp_edit = ProjectGatepass.objects.filter(
                    pk=int(edit_pk), project=self.object, is_active=True
                ).first()
            if gp_edit:
                context['gatepass_form'] = ProjectGatepassForm(instance=gp_edit, project=self.object)
                context['editing_gatepass_pk'] = gp_edit.pk
            else:
                context['gatepass_form'] = ProjectGatepassForm(project=self.object)
                context['editing_gatepass_pk'] = None
        context['open_gatepass_create'] = (
            self.request.GET.get('open_gatepass') == '1' and context.get('editing_gatepass_pk') is None
        )

        members = list(
            self.object.members.all().order_by('first_name', 'last_name', 'username')
        )
        all_gp = list(
            self.object.gatepasses.filter(is_active=True)
            .select_related('member')
            .order_by('-expiry_date', '-created_at')
        )
        by_member = {}
        for g in all_gp:
            by_member.setdefault(g.member_id, []).append(g)
        today = date.today()
        context['member_gatepass_rows'] = [
            {
                'member': m,
                'gatepass': pick_display_gatepass(by_member.get(m.pk, []), today),
            }
            for m in members
        ]
        context['project_gatepasses'] = all_gp
        context['can_edit'] = self.object.allows_edit_by(self.request.user)
        from .approval_rules import (
            user_can_approve_project_completion,
            user_can_approve_project_conversion,
            user_can_approve_project_operation_access,
            user_can_request_project_operation_access,
        )
        from .operation_access import (
            project_created_from_estimate,
            project_has_customer_advance,
            project_has_paid_invoice,
            project_operations_locked,
        )

        context['project_operations_locked'] = project_operations_locked(self.object)
        context['project_from_estimate'] = project_created_from_estimate(self.object)
        context['project_has_paid_invoice'] = project_has_paid_invoice(self.object)
        context['project_has_customer_advance'] = project_has_customer_advance(self.object)
        context['can_request_operation_access'] = user_can_request_project_operation_access(
            self.request.user, self.object
        )
        context['can_approve_project_operation_access'] = user_can_approve_project_operation_access(
            self.request.user, self.object
        )
        context['operation_access_pending'] = self.object.operation_access_status == 'pending'
        context['can_approve_project_completion'] = user_can_approve_project_completion(
            self.request.user, self.object
        )
        context['can_approve_project_conversion'] = user_can_approve_project_conversion(
            self.request.user, self.object
        )
        context['conversion_approval_pending'] = (
            self.object.status == 'draft'
            and self.object.conversion_approval_status == 'pending'
        )
        from .project_approval_comments import (
            project_completion_rejection_detail,
            project_conversion_rejection_detail,
            project_operation_access_rejection_detail,
        )

        context['completion_rejection_detail'] = project_completion_rejection_detail(self.object)
        context['conversion_rejection_detail'] = project_conversion_rejection_detail(self.object)
        context['operation_access_rejection_detail'] = project_operation_access_rejection_detail(
            self.object
        )
        context['can_request_project_completion'] = (
            context['can_edit']
            and self.object.status not in ('completed', 'draft', 'cancelled')
            and self.object.edit_approval_status != 'pending'
            and self.object.conversion_approval_status != 'pending'
        )
        context['can_create_projects'] = self.request.user.is_superuser or PermissionChecker.has_permission(
            self.request.user, 'projects', 'create'
        )
        pe = self.object.project_expenses.filter(is_active=True).exclude(
            status='rejected'
        ).exclude(vendor_bill__isnull=False)   # bill-synced rows counted via vendor bills below
        agg = pe.aggregate(s=Sum('total_amount'), c=Count('id'))
        manual_expenses_total = agg['s'] if agg['s'] is not None else Decimal('0.00')
        context['manual_expenses_total'] = manual_expenses_total
        context['has_manual_expenses'] = (agg['c'] or 0) > 0

        # Vendor bills linked to this project (direct FK or via purchase order)
        from .project_vendor_bills import vendor_bills_queryset_for_project, vendor_bills_total_for_project

        vendor_bills = vendor_bills_queryset_for_project(self.object)
        bills_total = vendor_bills_total_for_project(self.object)
        context['project_vendor_bills'] = vendor_bills
        context['project_vendor_bills_total'] = bills_total
        context['has_vendor_bills'] = vendor_bills.exists()

        inventory_spend = project_inventory_spend_total(self.object)
        context['inventory_spend_total'] = inventory_spend

        labour_rows, labour_hours, labour_cost = project_labour_summary(self.object)
        context['labour_rows'] = labour_rows
        context['labour_total_hours'] = labour_hours
        context['labour_total_cost'] = labour_cost
        context['show_labour_card'] = (
            self.object.technicians.exists() or labour_hours > 0 or labour_cost > 0
        )

        recorded = manual_expenses_total + bills_total + inventory_spend + (labour_cost or Decimal('0.00'))
        context['recorded_expenses_total'] = recorded
        budget_prop = self.object.sync_financials_from_linked_estimates()
        context['budget_profit'] = budget_prop - recorded
        estimate_total = self.object.estimate_total_amount
        context['project_estimate_total'] = estimate_total
        context['header_profit_vs_expenses'] = estimate_total - recorded
        context['header_profit_label'] = 'Quotation price − total expense'
        from .project_receipt_metrics import (
            linked_invoices_for_project_display,
            project_linked_invoice_payment_summary,
            project_receipt_totals,
        )

        receipt = project_receipt_totals(self.object)
        invoice_pay = project_linked_invoice_payment_summary(self.object)
        context['project_invoiced_amount'] = receipt['invoiced_amount']
        context['project_received_amount'] = receipt['received_amount']
        context['project_balance_amount'] = receipt['balance_amount']
        context['project_advance_received'] = receipt['advance_received']
        context['project_invoice_paid'] = receipt['invoice_paid']
        context['project_invoice_total'] = invoice_pay['invoice_total_amount']
        context['project_invoice_paid_display'] = invoice_pay['invoice_paid_amount']
        context['project_invoice_outstanding'] = invoice_pay['invoice_outstanding']
        context['linked_sales_invoices'] = linked_invoices_for_project_display(self.object)
        context['can_create_sales_invoice'] = (
            self.request.user.is_superuser
            or PermissionChecker.has_permission(self.request.user, 'sales', 'create')
        )
        if budget_prop > 0:
            pct = (recorded / budget_prop * Decimal('100')).quantize(Decimal('0.1'))
            context['budget_pct_used'] = pct
            context['budget_over'] = recorded > budget_prop
            cap = Decimal('100')
            context['budget_bar_width'] = float(pct if pct <= cap else cap)
        else:
            context['budget_pct_used'] = None
            context['budget_bar_width'] = None
            context['budget_over'] = False
        context['has_recorded_expenses'] = recorded > 0
        context['today'] = date.today()
        context['gatepass_alert_horizon'] = date.today() + timedelta(days=10)
        context['public_uploads'] = (
            self.object.public_uploads.filter(is_active=True).order_by('-created_at')
        )
        from .project_expense_comparison import build_project_expense_comparison_context

        context.update(
            build_project_expense_comparison_context(
                project=self.object,
                source_estimate=source_estimate,
                manual_expenses_total=manual_expenses_total,
                bills_total=bills_total,
                inventory_spend=inventory_spend,
                labour_cost=labour_cost,
            )
        )
        from .member_roles import build_project_team_display

        context['project_team'] = build_project_team_display(self.object)
        context['can_manage_gatepass'] = (
            self.request.user.is_superuser
            or PermissionChecker.has_permission(self.request.user, 'projects', 'create')
            or PermissionChecker.has_permission(self.request.user, 'projects', 'edit')
        )
        context['item_delivery_groups'] = project_delivery_summary_groups(self.object)
        context['item_return_rows'] = project_return_history_rows(self.object)
        context['item_activity_timeline'] = project_item_activity_timeline(self.object)
        context['has_item_deliveries'] = project_has_delivery_history(self.object)
        can_deliver = self.request.user.is_superuser or PermissionChecker.has_permission(
            self.request.user, 'inventory', 'edit'
        )
        context['can_deliver_items'] = can_deliver and self.object.allows_edit_by(self.request.user)
        if 'item_delivery_form' in kwargs:
            context['item_delivery_form'] = kwargs['item_delivery_form']
        else:
            context['item_delivery_form'] = ProjectItemDeliveryForm(
                project=self.object,
                initial={'delivered_date': timezone.now().date()},
            )
        if 'item_return_form' in kwargs:
            context['item_return_form'] = kwargs['item_return_form']
        else:
            context['item_return_form'] = ProjectItemReturnForm(
                project=self.object,
                initial={'returned_date': timezone.now().date()},
            )
        from apps.inventory.models import ConsumableRequest

        context['project_item_requests'] = (
            ConsumableRequest.objects.filter(project=self.object, is_active=True)
            .select_related('requested_by')
            .prefetch_related('items__item')
            .order_by('-created_at')
        )
        return context

    def _post_save_gatepass(self, request):
        """Gate passes can be managed even when project operations are locked."""
        from .conversion_approval import project_awaiting_conversion_approval

        if project_awaiting_conversion_approval(self.object):
            messages.error(
                request,
                'This project is locked until conversion from quotation is approved.',
            )
            return redirect('projects:project_detail', pk=self.object.pk)

        gatepass_id = request.POST.get('gatepass_id')
        if gatepass_id:
            if not (
                request.user.is_superuser
                or PermissionChecker.has_permission(request.user, 'projects', 'edit')
            ):
                messages.error(request, 'Permission denied.')
                return redirect('projects:project_detail', pk=self.object.pk)
            gp = get_object_or_404(
                ProjectGatepass,
                pk=gatepass_id,
                project=self.object,
                is_active=True,
            )
            form = ProjectGatepassForm(request.POST, instance=gp, project=self.object)
        else:
            if not (
                request.user.is_superuser
                or PermissionChecker.has_permission(request.user, 'projects', 'create')
            ):
                messages.error(request, 'Permission denied.')
                return redirect('projects:project_detail', pk=self.object.pk)
            form = ProjectGatepassForm(request.POST, project=self.object)
        if form.is_valid():
            obj = form.save(commit=False)
            obj.project = self.object
            obj.save()
            who = obj.member.get_full_name() or obj.member.username
            if gatepass_id:
                messages.success(request, f'Gate pass updated for {who}.')
            else:
                messages.success(request, f'Gate pass added for {who}.')
            return redirect('projects:project_detail', pk=self.object.pk)
        messages.error(request, 'Please correct the gate pass errors below.')
        edit_pk_val = None
        if gatepass_id and str(gatepass_id).isdigit():
            edit_pk_val = int(gatepass_id)
        context = self.get_context_data(
            gatepass_form=form,
            editing_gatepass_pk=edit_pk_val,
        )
        return self.render_to_response(context)

    def post(self, request, *args, **kwargs):
        from .conversion_approval import project_awaiting_conversion_approval
        from .operation_access import project_operations_locked

        self.object = self.get_object()
        action = request.POST.get('action', 'add_task')

        if action == 'save_gatepass':
            return self._post_save_gatepass(request)

        if project_awaiting_conversion_approval(self.object):
            messages.error(
                request,
                'This project is locked until conversion from quotation is approved.',
            )
            return redirect('projects:project_detail', pk=self.object.pk)
        if project_operations_locked(self.object):
            messages.error(
                request,
                'This project is locked. Create and pay a linked invoice, or request operation access approval.',
            )
            return redirect('projects:project_detail', pk=self.object.pk)

        if action == 'record_item_delivery':
            if not self.object.allows_edit_by(request.user):
                messages.error(request, 'This project cannot be edited.')
                return redirect('projects:project_detail', pk=self.object.pk)
            if not (
                request.user.is_superuser
                or PermissionChecker.has_permission(request.user, 'inventory', 'edit')
            ):
                messages.error(request, 'Permission denied.')
                return redirect('projects:project_detail', pk=self.object.pk)
            form = ProjectItemDeliveryForm(request.POST, project=self.object)
            if form.is_valid():
                try:
                    result = deliver_items_to_project(
                        self.object,
                        form.cleaned_data['item'],
                        form.cleaned_data['quantity'],
                        form.cleaned_data['delivered_date'],
                        request.user,
                    )
                    serials = result.get('serials') or []
                    if serials:
                        nums = ', '.join(s.model_number for s in serials)
                        messages.success(
                            request,
                            f'Delivered {len(serials)} unit(s) of {form.cleaned_data["item"].name} '
                            f'(FIFO: {nums}).',
                        )
                    else:
                        messages.success(
                            request,
                            f'Delivered {form.cleaned_data["quantity"]} × {form.cleaned_data["item"].name}.',
                        )
                except ValidationError as exc:
                    msgs = exc.messages if hasattr(exc, 'messages') else [str(exc)]
                    for msg in msgs:
                        messages.error(request, msg)
                    context = self.get_context_data(item_delivery_form=form)
                    return self.render_to_response(context)
                delivery = (
                    ProjectItemDelivery.objects.filter(
                        project=self.object,
                        item=form.cleaned_data['item'],
                        delivered_date=form.cleaned_data['delivered_date'],
                        delivered_by=request.user,
                    )
                    .order_by('-pk')
                    .first()
                )
                if delivery:
                    return redirect('projects:item_delivery_detail', pk=delivery.pk)
                return redirect('projects:project_detail', pk=self.object.pk)
            messages.error(request, 'Please correct the delivery form errors below.')
            context = self.get_context_data(item_delivery_form=form)
            return self.render_to_response(context)

        if action == 'return_item_stock':
            if not (
                request.user.is_superuser
                or PermissionChecker.has_permission(request.user, 'inventory', 'edit')
            ):
                messages.error(request, 'Permission denied.')
                return redirect('projects:project_detail', pk=self.object.pk)
            form = ProjectItemReturnForm(request.POST, project=self.object)
            if form.is_valid():
                try:
                    result = return_items_from_project(
                        self.object,
                        form.cleaned_data['item'],
                        form.cleaned_data['quantity'],
                        form.cleaned_data['returned_date'],
                        request.user,
                    )
                    serials = result.get('serials') or []
                    if serials:
                        nums = ', '.join(s.model_number for s in serials)
                        messages.success(
                            request,
                            f'Returned {len(serials)} unit(s) of {form.cleaned_data["item"].name} '
                            f'to stock ({nums}).',
                        )
                    else:
                        messages.success(
                            request,
                            f'Returned {form.cleaned_data["quantity"]} × {form.cleaned_data["item"].name} to stock.',
                        )
                except ValidationError as exc:
                    msgs = exc.messages if hasattr(exc, 'messages') else [str(exc)]
                    for msg in msgs:
                        messages.error(request, msg)
                    context = self.get_context_data(item_return_form=form)
                    return self.render_to_response(context)
                return redirect('projects:project_detail', pk=self.object.pk)
            messages.error(request, 'Please correct the return form errors below.')
            context = self.get_context_data(item_return_form=form)
            return self.render_to_response(context)

        if action == 'bulk_deliver_items':
            if not (
                request.user.is_superuser
                or PermissionChecker.has_permission(request.user, 'inventory', 'edit')
            ):
                messages.error(request, 'Permission denied.')
                return redirect('projects:project_detail', pk=self.object.pk)
            if not self.object.allows_edit_by(request.user):
                messages.error(request, 'This project cannot be edited.')
                return redirect('projects:project_detail', pk=self.object.pk)

            line_ids = request.POST.getlist('line_id')
            item_ids = request.POST.getlist('item_id')
            quantities = request.POST.getlist('quantity')
            if not line_ids:
                messages.error(request, 'Select at least one item to deliver.')
                return redirect('projects:project_detail', pk=self.object.pk)

            from apps.inventory.models import Item

            today = timezone.now().date()
            delivered = 0
            failed = []

            for i, line_pk in enumerate(line_ids):
                if not line_pk.isdigit():
                    continue
                item_pk = item_ids[i] if i < len(item_ids) else ''
                qty_raw = quantities[i] if i < len(quantities) else ''
                if not item_pk.isdigit():
                    failed.append('Invalid item on one of the selected lines.')
                    continue

                line = ProjectItemLine.objects.filter(
                    pk=int(line_pk),
                    project=self.object,
                ).first()
                if not line or not line.inventory_item_id:
                    failed.append('One selected line is no longer valid.')
                    continue

                item = Item.objects.filter(pk=int(item_pk), is_active=True).first()
                if not item or item.pk != line.inventory_item_id:
                    failed.append(f'{line.description or "Item"}: line mismatch.')
                    continue

                remaining = project_item_remaining_qty(self.object, item) or Decimal('0')
                max_qty = min(remaining, line.quantity)
                from apps.inventory.quantity import parse_quantity

                try:
                    qty = parse_quantity(qty_raw, label=item.name)
                except ValidationError as exc:
                    failed.append(exc.messages[0])
                    continue

                if qty <= 0:
                    failed.append(f'{item.name}: quantity must be greater than zero.')
                    continue
                if qty > max_qty:
                    failed.append(
                        f'{item.name}: you can deliver at most {max_qty} '
                        f'(listed qty {line.quantity}).'
                    )
                    continue

                try:
                    result = deliver_items_to_project(
                        self.object,
                        item,
                        qty,
                        today,
                        request.user,
                    )
                    delivered += 1
                except ValidationError as exc:
                    msg = exc.messages[0] if exc.messages else str(exc)
                    failed.append(f'{item.name}: {msg}')

            if delivered:
                messages.success(
                    request,
                    f'Delivered {delivered} item(s) to the project.',
                )
            for msg in failed[:5]:
                messages.warning(request, msg)
            if len(failed) > 5:
                messages.warning(
                    request,
                    f'…and {len(failed) - 5} more item(s) could not be delivered.',
                )
            if not delivered and not failed:
                messages.info(request, 'No items were delivered.')
            from .public_item_request import mark_consumable_requests_fulfilled_when_delivered

            mark_consumable_requests_fulfilled_when_delivered(self.object, request.user)
            return redirect('projects:project_detail', pk=self.object.pk)

        if action in ('inline_deliver_item', 'inline_return_item'):
            if not (
                request.user.is_superuser
                or PermissionChecker.has_permission(request.user, 'inventory', 'edit')
            ):
                messages.error(request, 'Permission denied.')
                return redirect('projects:project_detail', pk=self.object.pk)
            if not self.object.allows_edit_by(request.user):
                messages.error(request, 'This project cannot be edited.')
                return redirect('projects:project_detail', pk=self.object.pk)

            item_pk = request.POST.get('item_id', '').strip()
            if not item_pk.isdigit():
                messages.error(request, 'Invalid item.')
                return redirect('projects:project_detail', pk=self.object.pk)

            from apps.inventory.models import Item

            item = get_object_or_404(Item, pk=int(item_pk), is_active=True)
            line_pk = request.POST.get('line_id', '').strip()
            max_qty = None
            if line_pk.isdigit():
                line = ProjectItemLine.objects.filter(
                    pk=int(line_pk),
                    project=self.object,
                    inventory_item=item,
                ).first()
                if line:
                    if action == 'inline_deliver_item':
                        remaining = project_item_remaining_qty(self.object, item) or Decimal('0')
                        max_qty = min(remaining, line.quantity)
                    else:
                        returnable = project_item_returnable_qty(self.object, item)
                        max_qty = min(returnable, line.quantity)

            from apps.inventory.quantity import parse_quantity

            try:
                qty = parse_quantity(request.POST.get('quantity', ''), label='Quantity')
            except ValidationError as exc:
                messages.error(request, exc.messages[0])
                return redirect('projects:project_detail', pk=self.object.pk)

            if qty <= 0:
                messages.error(request, 'Quantity must be greater than zero.')
                return redirect('projects:project_detail', pk=self.object.pk)

            if max_qty is not None and qty > max_qty:
                if action == 'inline_deliver_item':
                    messages.error(
                        request,
                        f'You can deliver at most {max_qty} for this line (listed qty {line.quantity}).',
                    )
                else:
                    messages.error(
                        request,
                        f'You can return at most {max_qty} for this line.',
                    )
                return redirect('projects:project_detail', pk=self.object.pk)

            today = timezone.now().date()
            try:
                if action == 'inline_deliver_item':
                    result = deliver_items_to_project(
                        self.object,
                        item,
                        qty,
                        today,
                        request.user,
                    )
                    serials = result.get('serials') or []
                    if serials:
                        messages.success(
                            request,
                            f'Delivered {len(serials)} unit(s) of {item.name} to the project.',
                        )
                    else:
                        messages.success(
                            request,
                            f'Delivered {qty} × {item.name} to the project.',
                        )
                else:
                    result = return_items_from_project(
                        self.object,
                        item,
                        qty,
                        today,
                        request.user,
                    )
                    serials = result.get('serials') or []
                    if serials:
                        messages.success(
                            request,
                            f'Returned {len(serials)} unit(s) of {item.name} to stock.',
                        )
                    else:
                        messages.success(
                            request,
                            f'Returned {qty} × {item.name} to stock.',
                        )
            except ValidationError as exc:
                messages.error(request, exc.messages[0] if exc.messages else str(exc))
            else:
                from .public_item_request import mark_consumable_requests_fulfilled_when_delivered

                mark_consumable_requests_fulfilled_when_delivered(self.object, request.user)
            return redirect('projects:project_detail', pk=self.object.pk)

        if action == 'return_serial_unit':
            if not (
                request.user.is_superuser
                or PermissionChecker.has_permission(request.user, 'inventory', 'edit')
            ):
                messages.error(request, 'Permission denied.')
                return redirect('projects:project_detail', pk=self.object.pk)
            serial_pk = request.POST.get('serial_pk')
            return_date = timezone.now().date()
            try:
                sn = return_serial_unit_from_project(
                    self.object,
                    int(serial_pk),
                    return_date,
                    request.user,
                )
                messages.success(
                    request,
                    f'Returned {sn.model_number} ({sn.item.name}) to inventory stock.',
                )
            except (ValidationError, ValueError, TypeError) as exc:
                msgs = exc.messages if hasattr(exc, 'messages') else [str(exc)]
                for msg in msgs:
                    messages.error(request, msg)
            return redirect('projects:project_detail', pk=self.object.pk)

        if not (request.user.is_superuser or PermissionChecker.has_permission(request.user, 'projects', 'create')):
            messages.error(request, 'Permission denied.')
            return redirect('projects:project_detail', pk=self.object.pk)

        form = ProjectTaskCreateForm(request.POST)
        if form.is_valid():
            members = list(form.cleaned_data['members'])
            if not members:
                form.add_error('members', 'Select at least one member.')
                context = self.get_context_data(task_form=form)
                return self.render_to_response(context)

            link = reverse('projects:task_list') + f'?project={self.object.pk}'
            customer = self.object.customer if self.object.customer_id else None
            created_count = 0
            for member in members:
                task = Task.objects.create(
                    project=self.object,
                    customer=customer,
                    name=form.cleaned_data['name'],
                    description=form.cleaned_data['description'],
                    start_date=form.cleaned_data['start_date'],
                    due_date=form.cleaned_data['due_date'],
                    assigned_to=member,
                    status=form.cleaned_data['status'],
                    priority=form.cleaned_data['priority'],
                    estimated_hours=form.cleaned_data['estimated_hours'] or Decimal('0.00'),
                )
                created_count += 1
                notify_if_new_assignee(
                    member,
                    request.user,
                    f'Task assigned: {task.name}',
                    f'{self.object.project_code} — {task.name}',
                    link,
                )
            if created_count == 1:
                messages.success(request, f'Task {form.cleaned_data["name"]} created.')
            else:
                messages.success(
                    request,
                    f'{created_count} tasks created for {form.cleaned_data["name"]}.',
                )
            return redirect('projects:project_detail', pk=self.object.pk)
        messages.error(request, 'Please correct the errors below.')
        context = self.get_context_data()
        context['task_form'] = form
        return self.render_to_response(context)


@login_required
def task_set_status(request, pk):
    """POST: update task status from list (inline). Fields: status, next (optional relative URL)."""
    if request.method != 'POST':
        return HttpResponseNotAllowed(['POST'])

    task = get_object_or_404(Task, pk=pk, is_active=True)

    if not (request.user.is_superuser or PermissionChecker.has_permission(request.user, 'projects', 'edit')):
        messages.error(request, 'Permission denied.')
        return redirect('projects:task_list')

    if task.project_id:
        from .operation_access import project_operations_locked

        if project_operations_locked(task.project):
            messages.error(
                request,
                'This project is locked until a linked invoice is paid or update access is approved.',
            )
            return redirect('projects:project_detail', pk=task.project_id)

    status = request.POST.get('status')
    valid_statuses = [c[0] for c in Task.STATUS_CHOICES]
    if status not in valid_statuses:
        messages.error(request, 'Invalid status.')
        return redirect('projects:task_list')

    if task.status != status:
        task.status = status
        task.save(update_fields=['status'])
        messages.success(request, f'Task status updated to {task.get_status_display()}.')

    next_url = request.POST.get('next', '').strip()
    if next_url and next_url.startswith('/') and not next_url.startswith('//'):
        return redirect(next_url)
    return redirect('projects:task_list')


@login_required
def task_update_status(request, pk, status):
    from .operation_access import project_operations_locked

    task = get_object_or_404(Task, pk=pk)
    valid_statuses = {c[0] for c in Task.STATUS_CHOICES}
    if status not in valid_statuses:
        messages.error(request, 'Invalid task status.')
    elif task.project_id and project_operations_locked(task.project):
        messages.error(
            request,
            'This project is locked. Create and pay a linked invoice, or request operation access approval.',
        )
    elif request.user.is_superuser or PermissionChecker.has_permission(request.user, 'projects', 'edit'):
        task.status = status
        task.save(update_fields=['status', 'updated_at'])
        messages.success(request, f'Task status updated to {task.get_status_display()}.')
    else:
        messages.error(request, 'Permission denied.')
    if task.project_id:
        return redirect('projects:project_detail', pk=task.project.pk)
    return redirect('projects:task_list')


# ============ PROJECT ITEM DELIVERY VIEWS ============

class ItemDeliveryListView(PermissionRequiredMixin, ListView):
    model = ProjectItemDelivery
    template_name = 'projects/item_delivery_list.html'
    context_object_name = 'deliveries'
    module_name = 'projects'
    permission_type = 'view'
    paginate_by = 30

    def get_queryset(self):
        qs = ProjectItemDelivery.objects.select_related(
            'project', 'item', 'delivered_by', 'delivered_by__employee_profile',
        ).order_by('-delivered_date', '-pk')

        search = self.request.GET.get('search')
        if search:
            qs = qs.filter(
                Q(project__name__icontains=search)
                | Q(project__project_code__icontains=search)
                | Q(item__name__icontains=search)
                | Q(item__item_code__icontains=search)
            )

        project_id = self.request.GET.get('project')
        if project_id:
            qs = qs.filter(project_id=project_id)

        return qs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['title'] = 'Project Item Deliveries'
        context['projects'] = Project.objects.filter(is_active=True).order_by('project_code')
        context['can_create'] = (
            self.request.user.is_superuser
            or PermissionChecker.has_permission(self.request.user, 'inventory', 'edit')
        )
        return context


class ItemDeliveryDetailView(PermissionRequiredMixin, DetailView):
    model = ProjectItemDelivery
    template_name = 'projects/item_delivery_detail.html'
    context_object_name = 'delivery'
    module_name = 'projects'
    permission_type = 'view'

    def get_queryset(self):
        return ProjectItemDelivery.objects.select_related(
            'project', 'item', 'delivered_by', 'delivered_by__employee_profile',
        )


class ItemDeliveryCreateView(PermissionRequiredMixin, FormView):
    form_class = ProjectItemDeliveryForm
    template_name = 'projects/item_delivery_form.html'
    module_name = 'inventory'
    permission_type = 'edit'

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        project_id = self.request.GET.get('project')
        if project_id:
            kwargs['project'] = get_object_or_404(Project, pk=project_id, is_active=True)
        return kwargs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['title'] = 'Record Item Delivery'
        context['delivered_by'] = self.request.user
        return context

    def get_initial(self):
        initial = super().get_initial()
        initial['delivered_date'] = timezone.now().date()
        return initial

    def form_valid(self, form):
        project = form.cleaned_data['project']
        from .conversion_approval import project_awaiting_conversion_approval
        from .operation_access import project_operations_locked

        if project_awaiting_conversion_approval(project):
            messages.error(
                self.request,
                'This project is locked until conversion from quotation is approved.',
            )
            return self.form_invalid(form)
        if project_operations_locked(project):
            messages.error(
                self.request,
                'This project is locked until a linked invoice is paid or update access is approved.',
            )
            return self.form_invalid(form)
        if not project.allows_edit_by(self.request.user):
            messages.error(self.request, 'This project cannot be edited.')
            return self.form_invalid(form)

        try:
            result = deliver_items_to_project(
                project,
                form.cleaned_data['item'],
                form.cleaned_data['quantity'],
                form.cleaned_data['delivered_date'],
                self.request.user,
            )
        except ValidationError as exc:
            msgs = exc.messages if hasattr(exc, 'messages') else [str(exc)]
            for msg in msgs:
                messages.error(self.request, msg)
            return self.form_invalid(form)

        delivery = (
            ProjectItemDelivery.objects.filter(
                project=project,
                item=form.cleaned_data['item'],
                delivered_date=form.cleaned_data['delivered_date'],
                delivered_by=self.request.user,
            )
            .order_by('-pk')
            .first()
        )
        serials = result.get('serials') or []
        if serials:
            nums = ', '.join(s.model_number for s in serials)
            messages.success(
                self.request,
                f'Delivered {len(serials)} unit(s) of {form.cleaned_data["item"].name} (FIFO: {nums}).',
            )
        else:
            messages.success(
                self.request,
                f'Delivered {form.cleaned_data["quantity"]} × {form.cleaned_data["item"].name}.',
            )
        if delivery:
            return redirect('projects:item_delivery_detail', pk=delivery.pk)
        return redirect('projects:project_detail', pk=project.pk)


# ============ PROJECT EXPENSE VIEWS ============

class ProjectExpenseListView(PermissionRequiredMixin, ListView):
    """List all project expenses with filters."""
    model = ProjectExpense
    template_name = 'projects/expense_list.html'
    context_object_name = 'expenses'
    module_name = 'projects'
    permission_type = 'view'
    paginate_by = 25
    
    def get_queryset(self):
        queryset = ProjectExpense.objects.filter(is_active=True).select_related(
            'project', 'vendor', 'approved_by', 'journal_entry', 'vendor_bill',
        )
        
        search = self.request.GET.get('search')
        if search:
            queryset = queryset.filter(
                Q(expense_number__icontains=search) |
                Q(description__icontains=search) |
                Q(project__name__icontains=search)
            )
        
        project = self.request.GET.get('project')
        if project:
            queryset = queryset.filter(project_id=project)
        
        status = self.request.GET.get('status')
        if status:
            queryset = queryset.filter(status=status)
        
        category = self.request.GET.get('category')
        if category:
            queryset = queryset.filter(category=category)
        
        return queryset
    
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['title'] = 'Project Expenses'
        context['projects'] = Project.objects.filter(is_active=True)
        context['status_choices'] = ProjectExpense.STATUS_CHOICES
        context['category_choices'] = ProjectExpense.CATEGORY_CHOICES
        context['can_create'] = self.request.user.is_superuser or PermissionChecker.has_permission(self.request.user, 'projects', 'create')
        context['can_approve'] = self.request.user.is_superuser or PermissionChecker.has_permission(self.request.user, 'projects', 'edit')
        
        # Metrics
        all_expenses = ProjectExpense.objects.filter(is_active=True)
        context['total_expenses'] = all_expenses.count()
        context['total_amount'] = all_expenses.aggregate(Sum('total_amount'))['total_amount__sum'] or Decimal('0.00')
        context['pending_approval'] = all_expenses.filter(status='draft').count()
        context['posted_count'] = all_expenses.filter(status='posted').count()
        
        return context


class ProjectExpenseCreateView(CreatePermissionMixin, CreateView):
    """Create a new project expense."""
    model = ProjectExpense
    form_class = ProjectExpenseForm
    template_name = 'projects/expense_form.html'
    module_name = 'projects'
    
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['title'] = 'Create Project Expense'
        return context
    
    def get_initial(self):
        initial = super().get_initial()
        project_id = self.request.GET.get('project')
        if project_id:
            initial['project'] = project_id
        initial['expense_date'] = date.today()
        return initial
    
    def form_valid(self, form):
        messages.success(self.request, f'Project expense created: {form.instance.expense_number}')
        response = super().form_valid(form)
        expense = self.object
        link = reverse('projects:expense_detail', kwargs={'pk': expense.pk})
        mgr = expense.project.manager
        if mgr and mgr.pk != self.request.user.pk:
            notify_user(
                mgr,
                f'New project expense {expense.expense_number}',
                f'{expense.description} — AED {expense.total_amount} (pending approval).',
                link,
            )
        return response

    def get_success_url(self):
        return reverse('projects:expense_detail', kwargs={'pk': self.object.pk})


class ProjectExpenseUpdateView(UpdatePermissionMixin, UpdateView):
    """Update a project expense."""
    model = ProjectExpense
    form_class = ProjectExpenseForm
    template_name = 'projects/expense_form.html'
    module_name = 'projects'
    
    def get_queryset(self):
        return ProjectExpense.objects.select_related(
            'project', 'vendor', 'vendor_bill', 'approved_by', 'expense_account', 'journal_entry',
        ).filter(status='draft')
    
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['title'] = f'Edit Expense: {self.object.expense_number}'
        return context
    
    def form_valid(self, form):
        messages.success(self.request, f'Project expense updated: {form.instance.expense_number}')
        return super().form_valid(form)

    def get_success_url(self):
        return reverse('projects:expense_detail', kwargs={'pk': self.object.pk})


class ProjectExpenseDetailView(PermissionRequiredMixin, DetailView):
    """View project expense detail."""
    model = ProjectExpense
    template_name = 'projects/expense_detail.html'
    context_object_name = 'expense'
    module_name = 'projects'
    permission_type = 'view'
    
    def get_queryset(self):
        return ProjectExpense.objects.select_related(
            'project', 'vendor', 'approved_by', 'expense_account', 'journal_entry', 'vendor_bill',
        )
    
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['title'] = f'Expense: {self.object.expense_number}'
        context['can_approve'] = (
            self.object.status == 'draft' and 
            (self.request.user.is_superuser or PermissionChecker.has_permission(self.request.user, 'projects', 'edit'))
        )
        context['can_post'] = (
            self.object.status == 'approved' and 
            not self.object.posted and
            (self.request.user.is_superuser or PermissionChecker.has_permission(self.request.user, 'projects', 'edit'))
        )
        
        if self.object.journal_entry:
            context['journal_lines'] = self.object.journal_entry.lines.all().select_related('account')
        
        return context


@login_required
def expense_approve(request, pk):
    """Approve a project expense."""
    expense = get_object_or_404(ProjectExpense, pk=pk, status='draft')
    
    if not (request.user.is_superuser or PermissionChecker.has_permission(request.user, 'projects', 'edit')):
        messages.error(request, 'Permission denied.')
        return redirect('projects:expense_detail', pk=pk)
    
    expense.status = 'approved'
    expense.approved_by = request.user
    expense.approved_date = timezone.now()
    expense.save(update_fields=['status', 'approved_by', 'approved_date'])
    
    messages.success(request, f'Expense {expense.expense_number} approved.')
    link = reverse('projects:expense_detail', kwargs={'pk': expense.pk})
    if expense.created_by_id and expense.created_by_id != request.user.pk:
        notify_user(
            expense.created_by,
            f'Expense approved: {expense.expense_number}',
            f'Approved by {request.user.get_full_name() or request.user.username}.',
            link,
        )
    return redirect('projects:expense_detail', pk=pk)


@login_required
def expense_reject(request, pk):
    """Reject a project expense."""
    expense = get_object_or_404(ProjectExpense, pk=pk, status='draft')
    
    if not (request.user.is_superuser or PermissionChecker.has_permission(request.user, 'projects', 'edit')):
        messages.error(request, 'Permission denied.')
        return redirect('projects:expense_detail', pk=pk)
    
    expense.status = 'rejected'
    expense.save(update_fields=['status'])
    
    messages.warning(request, f'Expense {expense.expense_number} rejected.')
    link = reverse('projects:expense_detail', kwargs={'pk': expense.pk})
    if expense.created_by_id and expense.created_by_id != request.user.pk:
        notify_user(
            expense.created_by,
            f'Expense rejected: {expense.expense_number}',
            f'Rejected by {request.user.get_full_name() or request.user.username}.',
            link,
        )
    return redirect('projects:expense_detail', pk=pk)


@login_required
def project_gatepass_delete(request, project_pk, pk):
    project = get_object_or_404(Project, pk=project_pk, is_active=True)
    if not (request.user.is_superuser or PermissionChecker.has_permission(request.user, 'projects', 'edit')):
        messages.error(request, 'Permission denied.')
        return redirect('projects:project_detail', pk=project_pk)
    gp = get_object_or_404(ProjectGatepass, pk=pk, project=project, is_active=True)
    if request.method != 'POST':
        return HttpResponseNotAllowed(['POST'])
    gp.is_active = False
    gp.save()
    messages.success(request, 'Gate pass removed.')
    return redirect('projects:project_detail', pk=project_pk)


@login_required
def project_delivery_note_pdf(request, pk):
    """Printable delivery note listing items delivered to the project site."""
    from apps.core.pdf_branding import (
        compact_pdf_header_for_delivery_note,
        merge_pdf_branding_with_compact_header,
        pdf_meta_row,
    )

    project = get_object_or_404(
        Project.objects.select_related('customer', 'manager'),
        pk=pk,
        is_active=True,
    )
    if not (request.user.is_superuser or PermissionChecker.has_permission(request.user, 'projects', 'view')):
        messages.error(request, 'Permission denied.')
        return redirect('projects:project_detail', pk=pk)

    lines = project_delivery_history_rows(project)
    if not lines:
        messages.error(request, 'No items have been delivered to this project yet.')
        return redirect('projects:project_detail', pk=pk)

    note_date = max((row['delivered_date'] for row in lines if row.get('delivered_date')), default=date.today())

    total_qty = sum((row['quantity'] for row in lines), Decimal('0'))
    note_number = f'DN-{project.project_code}'
    context = merge_pdf_branding_with_compact_header(
        request,
        {
            'project': project,
            'lines': lines,
            'note_number': note_number,
            'note_date': note_date,
            'total_qty': total_qty,
            'page_title': f'Delivery note — {project.project_code}',
            'back_url': reverse('projects:project_detail', kwargs={'pk': project.pk}),
            'back_label': 'Back to project',
        },
        compact_pdf_header_for_delivery_note(
            project,
            note_number=note_number,
            note_date=note_date,
            extra_rows=[
                pdf_meta_row('Total line items', len(lines)),
                pdf_meta_row('Total quantity', f'{total_qty:,.2f}'),
            ],
        ),
    )

    return render(request, 'projects/project_delivery_note_pdf.html', context)


@login_required
def item_delivery_note_pdf(request, pk):
    """Printable delivery note for a single item delivery record."""
    from apps.core.pdf_branding import (
        compact_pdf_header_for_delivery_note,
        merge_pdf_branding_with_compact_header,
        pdf_meta_row,
    )

    delivery = get_object_or_404(
        ProjectItemDelivery.objects.select_related(
            'project',
            'project__customer',
            'item',
            'delivered_by',
        ),
        pk=pk,
    )
    project = delivery.project
    if not (request.user.is_superuser or PermissionChecker.has_permission(request.user, 'projects', 'view')):
        messages.error(request, 'Permission denied.')
        return redirect('projects:item_delivery_detail', pk=pk)

    lines = delivery_note_lines_for_record(delivery)

    total_qty = sum((row['quantity'] for row in lines), Decimal('0'))
    note_number = f'DN-{project.project_code}-{delivery.pk}'
    context = merge_pdf_branding_with_compact_header(
        request,
        {
            'project': project,
            'lines': lines,
            'note_number': note_number,
            'note_date': delivery.delivered_date,
            'total_qty': total_qty,
            'page_title': f'Delivery note — {delivery.item.name}',
            'back_url': reverse('projects:item_delivery_detail', kwargs={'pk': delivery.pk}),
            'back_label': 'Back to delivery',
        },
        compact_pdf_header_for_delivery_note(
            project,
            note_number=note_number,
            note_date=delivery.delivered_date,
            extra_rows=[
                pdf_meta_row('Total line items', len(lines)),
                pdf_meta_row('Total quantity', f'{total_qty:,.2f}'),
            ],
        ),
    )

    return render(request, 'projects/project_delivery_note_pdf.html', context)


@login_required
def project_report_pdf(request, pk):
    """Printable full project report (scope, team, inventory, costs, tasks)."""
    from apps.reports.project_report_internal import build_project_report_internal
    from apps.projects.member_roles import build_project_team_display

    project = get_object_or_404(
        Project.objects.select_related('customer', 'manager')
        .prefetch_related(
            'members',
            'technicians',
            'members__employee_profile__designation',
            'members__employee_profile__department',
            'technicians__employee_profile__designation',
            'technicians__employee_profile__department',
        ),
        pk=pk,
        is_active=True,
    )
    if not (request.user.is_superuser or PermissionChecker.has_permission(request.user, 'projects', 'view')):
        messages.error(request, 'Permission denied.')
        return redirect('projects:project_detail', pk=pk)

    from apps.core.pdf_branding import (
        compact_pdf_header_for_project_report,
        merge_pdf_branding_with_compact_header,
    )

    report = build_project_report_internal(project=project, user=request.user)

    tasks = project.tasks.filter(is_active=True).select_related('assigned_to').order_by(
        'due_date', 'start_date', 'priority', 'name'
    )

    context = merge_pdf_branding_with_compact_header(
        request,
        {
            'project': project,
            'report': report,
            'team': build_project_team_display(project),
            'tasks': tasks,
            'page_title': f'Project report — {project.project_code}',
            'print_button_label': 'Print report',
        },
        compact_pdf_header_for_project_report(project, report),
    )

    return render(request, 'projects/project_report_pdf.html', context)


@login_required
def expense_post_to_accounting(request, pk):
    """Post approved expense to accounting."""
    expense = get_object_or_404(ProjectExpense, pk=pk)
    
    if not (request.user.is_superuser or PermissionChecker.has_permission(request.user, 'projects', 'edit')):
        messages.error(request, 'Permission denied.')
        return redirect('projects:expense_detail', pk=pk)
    
    if expense.status != 'approved':
        messages.error(request, 'Only approved expenses can be posted to accounting.')
        return redirect('projects:expense_detail', pk=pk)
    
    if expense.posted:
        messages.warning(request, f'Expense {expense.expense_number} already posted.')
        return redirect('projects:expense_detail', pk=pk)
    
    try:
        journal = expense.post_to_accounting(user=request.user)
        messages.success(request, f'Expense {expense.expense_number} posted to accounting. Journal: {journal.entry_number}')
    except Exception as e:
        messages.error(request, f'Error posting to accounting: {str(e)}')
    
    return redirect('projects:expense_detail', pk=pk)

