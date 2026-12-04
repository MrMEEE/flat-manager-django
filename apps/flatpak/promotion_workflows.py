"""Web and token API promotion dependency workflow."""
import json
import logging

from kombu.exceptions import OperationalError

from django.core.exceptions import PermissionDenied, ValidationError
from django.http import JsonResponse
from django.shortcuts import get_object_or_404
from django.contrib.auth.mixins import LoginRequiredMixin
from django.views import View
from django.db import IntegrityError, transaction

from apps.flatpak.models import (
    BstPromotion, Build, ExternalRef, ExternalRefPromotion, Promotion,
    PromotionWorkflow, Repository,
)
from apps.flatpak.utils.promotion_dependencies import (
    DependencyCheckError, ancestors, inspect_dependencies, resolve_items,
)
from apps.users.mixins import scope_queryset_for_user

logger = logging.getLogger(__name__)


class WorkflowDispatchError(Exception):
    def __init__(self, workflow):
        self.workflow = workflow
        super().__init__(workflow.error_message)


def fail_workflow(workflow, error):
    workflow.status = 'failed'
    workflow.error_message = str(error)
    if workflow.steps and workflow.steps[-1]['status'] == 'running':
        workflow.steps[-1].update(status='failed', error=str(error))
    workflow.save(update_fields=['status', 'steps', 'error_message', 'updated_at'])
    for model in (Promotion, BstPromotion, ExternalRefPromotion):
        model.objects.filter(workflow=workflow, status='pending').update(
            status='failed', error_message=f'Workflow stopped: {error}',
        )


def check_import_permissions(user, root, route_ids, organisation_id):
    from apps.flatpak.views import _scope_published_queryset, external_create_organisation

    external_create_organisation(user, organisation_id)
    for resource, action in (('externals', 'create'), ('externals', 'sync')):
        if scope_queryset_for_user(
            Repository.objects.filter(pk=root.pk), user, resource, action,
        ).count() != 1:
            raise PermissionDenied('Dependency import root access is required.')
    for action, legacy_action, ids in (
        ('externals', 'publish', {root.pk}), ('promotion', 'promote', route_ids),
    ):
        if _scope_published_queryset(
            Repository.objects.filter(pk__in=ids), user, action, 'externals', legacy_action,
        ).count() != len(ids):
            raise PermissionDenied('Dependency publication and promotion access is required along its route.')
    for resource, action, legacy_resource, legacy_action in (
        ('externals', 'sync', None, None),
        ('published_builds', 'externals', 'externals', 'publish'),
        ('published_builds', 'promotion', 'externals', 'promote'),
    ):
        allowed = user.permission_organisation_ids(resource, action)
        if legacy_resource and allowed is not None and not allowed:
            allowed = user.permission_organisation_ids(legacy_resource, legacy_action)
        if allowed is not None and organisation_id not in allowed:
            raise PermissionDenied('Imported dependency organisation is outside your sync, publication or promotion scope.')


def check_external_import_permissions(user, external):
    from apps.flatpak.views import _scope_published_queryset

    if not scope_queryset_for_user(
        ExternalRef.objects.filter(pk=external.pk), user, 'externals', 'sync',
    ).exists():
        raise PermissionDenied(f'Cannot sync dependency {external.ref}.')
    for action, legacy in (('externals', 'publish'), ('promotion', 'promote')):
        if not _scope_published_queryset(
            ExternalRef.objects.filter(pk=external.pk), user, action, 'externals', legacy,
        ).exists():
            raise PermissionDenied(f'Cannot publish or promote dependency {external.ref}.')


def workflow_plan(user, data):
    if not isinstance(data, dict):
        raise ValidationError('The request body must be an object.')
    items = resolve_items(user, data.get('items'))
    plan = inspect_dependencies(user, items)
    from apps.flatpak.views import external_create_organisation_context, _has_scoped_permission
    context = external_create_organisation_context(user)
    plan['import_organisations'] = list(
        context['external_create_organisations'].values('id', 'name')
    ) if context.get('external_create_requires_organisation') else []
    plan['import_organisation_required'] = context.get('external_create_requires_organisation', False)
    plan['default_organisation_id'] = context.get('external_create_default_organisation_id')
    plan['can_import'] = (
        _has_scoped_permission(user, 'externals', 'create')
        and _has_scoped_permission(user, 'externals', 'sync')
        and _has_scoped_permission(user, 'published_builds', 'externals', 'externals', 'publish')
        and _has_scoped_permission(user, 'published_builds', 'promotion', 'externals', 'promote')
    )
    return plan


def create_workflow(user, data):
    plan = workflow_plan(user, data)
    policy = data.get('dependency_policy', 'require')
    if policy not in ('require', 'import', 'ignore', 'accept'):
        raise ValidationError('Invalid dependency_policy.')
    accepted = data.get('accepted_repository_ids', [])
    if not isinstance(accepted, list) or any(type(pk) is not int for pk in accepted):
        raise ValidationError('accepted_repository_ids must be a list of repository IDs.')
    unresolved = [
        dep for dep in plan['missing_dependencies']
        if not any(not repo['related'] and repo['id'] in accepted
                   for repo in dep['repositories'])
    ]
    if unresolved and policy in ('require', 'accept'):
        raise ValidationError('Missing dependencies require import or an explicit override.')
    if policy == 'import':
        from apps.flatpak.views import external_create_organisation

        if not plan['can_import']:
            raise PermissionDenied('Dependency import requires External creation, sync, publication and promotion permissions.')
        organisation = external_create_organisation(user, data.get('organisation_id'))
        plan['organisation_id'] = organisation.pk if organisation else None
        repos = {
            repo.pk: repo for repo in scope_queryset_for_user(
                Repository.objects.filter(is_active=True).prefetch_related('parent_repos'),
                user, 'repositories', 'read',
            )
        }
        selections = data.get('import_roots', {})
        if not isinstance(selections, dict):
            raise ValidationError('import_roots must map source repository IDs to root IDs.')
        chosen = {}
        for item in plan['items']:
            source_id = item['source_repo_id']
            candidates = plan['import_roots'][source_id]
            root_id = selections.get(str(source_id))
            if root_id is None and len(candidates) == 1:
                root_id = candidates[0]['id']
            if root_id not in {r['id'] for r in candidates}:
                raise ValidationError('Choose a highest parent for each source repository.')
            chosen[str(source_id)] = root_id
        plan['chosen_roots'] = chosen
        for dep in unresolved:
            if not dep['upstream'] and not dep['repositories']:
                raise ValidationError(f"No import source is available for {dep['ref']}.")
            for index in dep['required_by']:
                item = plan['items'][index]
                root_id = chosen[str(item['source_repo_id'])]
                route_ids = (
                    ancestors(repos[item['source_repo_id']], repos) |
                    ancestors(repos[item['target_repo_id']], repos)
                )
                for pk in route_ids:
                    if root_id not in ancestors(repos[pk], repos):
                        if not any(r['id'] == pk for r in dep['repositories']):
                            raise ValidationError(
                                f"{dep['ref']} is also required in parent {repos[pk].name}; "
                                "populate that parent before using this import root."
                            )
                root = repos[root_id]
                check_import_permissions(user, root, route_ids, plan['organisation_id'])
                external = ExternalRef.objects.filter(repository=root, ref=dep['ref']).first()
                if external:
                    check_external_import_permissions(user, external)
    plan['dependency_policy'] = policy
    plan['accepted_repository_ids'] = accepted
    with transaction.atomic():
        workflow = PromotionWorkflow.objects.create(created_by=user, plan=plan)
        for item in sorted(plan['items'], key=lambda i: (i['kind'], i['id'], i['target_repo_id'])):
            model = ExternalRef if item['kind'] == 'external' else Build
            model.objects.select_for_update().get(pk=item['id'])
            resolve_items(user, [item])
            if item['kind'] == 'external':
                promotion, created = ExternalRefPromotion.objects.get_or_create(
                    external_ref_id=item['id'], external_ref_version_id=item['external_ref_version_id'],
                    target_repo_id=item['target_repo_id'],
                    defaults=dict(promoted_by=user, status='pending', workflow=workflow),
                )
            else:
                build = Build.objects.get(pk=item['id'])
                model = Promotion if item['kind'] == 'build' else BstPromotion
                relation = {'package': build.package} if item['kind'] == 'build' else {'bst_source': build.bst_source}
                promotion, created = model.objects.get_or_create(
                    build=build, target_repo_id=item['target_repo_id'],
                    defaults=dict(status='pending', promoted_by=user, workflow=workflow, **relation),
                )
            if not created:
                promotion.status = 'pending'
                promotion.error_message = ''
                promotion.completed_at = None
                promotion.workflow = workflow
                promotion.promoted_by = user
                promotion.save(update_fields=['status', 'error_message', 'completed_at', 'workflow', 'promoted_by'])
            item['promotion_id'] = promotion.pk
        workflow.plan = plan
        workflow.save(update_fields=['plan'])
    from apps.flatpak.tasks import promotion_workflow_task
    try:
        promotion_workflow_task.delay(workflow.pk)
    except (OperationalError, OSError) as exc:
        logger.exception('Cannot queue promotion workflow %s', workflow.pk)
        fail_workflow(workflow, f'Cannot queue workflow: {exc}')
        raise WorkflowDispatchError(workflow) from exc
    return workflow


def workflow_result(workflow):
    return dict(
        id=workflow.pk, status=workflow.status, steps=workflow.steps,
        error=workflow.error_message,
        accepted_repository_ids=workflow.plan.get('accepted_repository_ids', []),
        items=workflow.plan.get('items', []),
    )


class PromotionDependencyCheckView(LoginRequiredMixin, View):
    def post(self, request):
        try:
            plan = workflow_plan(request.user, json.loads(request.body))
        except (json.JSONDecodeError, TypeError, ValueError, ValidationError, DependencyCheckError) as exc:
            return JsonResponse({'error': str(exc)}, status=400)
        return JsonResponse(plan)


class PromotionWorkflowView(LoginRequiredMixin, View):
    def post(self, request):
        try:
            workflow = create_workflow(request.user, json.loads(request.body))
        except (json.JSONDecodeError, TypeError, ValueError, ValidationError, DependencyCheckError, IntegrityError) as exc:
            return JsonResponse({'error': str(exc)}, status=400)
        except WorkflowDispatchError as exc:
            return JsonResponse(workflow_result(exc.workflow), status=503)
        return JsonResponse(workflow_result(workflow), status=202)

    def get(self, request, pk):
        workflow = get_object_or_404(PromotionWorkflow, pk=pk, created_by=request.user)
        return JsonResponse(workflow_result(workflow))
