"""Execute a persisted promotion workflow, reporting each operation separately."""
import logging
import os
import subprocess

from django.conf import settings
from django.db import IntegrityError, transaction
from django.core.exceptions import PermissionDenied, ValidationError

from apps.flatpak.models import (
    BstPromotion, Build, ExternalRef, ExternalRefPromotion, ExternalRefVersion,
    FlatpakRemote, Promotion, PromotionWorkflow, Repository,
)
from apps.flatpak.utils.promotion_dependencies import (
    DependencyCheckError, ancestors, dependency_order, inspect_dependencies, read_refs, resolve_items,
)
from apps.users.mixins import scope_queryset_for_user

logger = logging.getLogger(__name__)


def execute_workflow(pk):
    from apps.flatpak.promotion_workflows import (
        check_external_import_permissions, check_import_permissions, fail_workflow,
    )
    from apps.flatpak.tasks import (
        promote_bst_task, promote_build_task, promote_external_ref_task,
        publish_external_ref_task, pull_external_ref_task,
    )

    with transaction.atomic():
        workflow = PromotionWorkflow.objects.select_for_update().get(pk=pk)
        if workflow.status != 'pending':
            return
        workflow.status = 'running'
        workflow.save(update_fields=['status', 'updated_at'])

    def step(label, operation):
        workflow.steps.append(dict(label=label, status='running', error=''))
        workflow.save(update_fields=['steps', 'updated_at'])
        operation()
        workflow.steps[-1]['status'] = 'completed'
        workflow.save(update_fields=['steps', 'updated_at'])

    def verify(record, expected):
        record.refresh_from_db()
        if record.status != expected:
            raise DependencyCheckError(record.error_message or f'Operation ended in {record.status}.')

    try:
        plan = workflow.plan
        user = workflow.created_by
        items = resolve_items(user, plan['items'], check_targets=False)
        for item, reserved in zip(items, plan['items']):
            item['promotion_id'] = reserved['promotion_id']
        repos = {
            repo.pk: repo for repo in Repository.objects.filter(is_active=True).prefetch_related('parent_repos')
        }
        imported = {}
        if plan['dependency_policy'] == 'import':
            for dep in plan['missing_dependencies']:
                if any(not r['related'] and r['id'] in plan['accepted_repository_ids']
                       for r in dep['repositories']):
                    continue
                for index in dep['required_by']:
                    item = items[index]
                    root_id = plan['chosen_roots'][str(item['source_repo_id'])]
                    key = (root_id, dep['ref'])
                    if key in imported:
                        continue
                    root = repos[root_id]
                    route_ids = (
                        ancestors(repos[item['source_repo_id']], repos) |
                        ancestors(repos[item['target_repo_id']], repos)
                    )
                    check_import_permissions(user, root, route_ids, plan.get('organisation_id'))
                    ext, created = ExternalRef.objects.get_or_create(
                        repository=root, ref=dep['ref'],
                        defaults=dict(created_by=user, status='pending'),
                    )
                    if created and plan.get('organisation_id'):
                        ext.organisations.add(plan['organisation_id'])
                    check_external_import_permissions(user, ext)

                    def import_dependency(ext=ext, dep=dep, root=root):
                        if dep['ref'] in read_refs(root):
                            result = subprocess.run(
                                ['ostree', 'rev-parse', f'--repo={root.repo_path}', dep['ref']],
                                capture_output=True, text=True, timeout=30,
                            )
                            if result.returncode:
                                raise DependencyCheckError(result.stderr.strip())
                            ext.commit_hash = result.stdout.strip()
                            ext.status = 'published'
                            ext.save(update_fields=['commit_hash', 'status'])
                            ExternalRefVersion.objects.get_or_create(
                                external_ref=ext, commit_hash=ext.commit_hash,
                                defaults=dict(ref=ext.ref, status='published'),
                            )
                            return
                        if ext.status in ('pulling', 'publishing'):
                            raise DependencyCheckError(
                                f'{ext.ref} has another import in progress; retry when it finishes.'
                            )
                        if dep['repositories']:
                            source = repos[dep['repositories'][0]['id']]
                            if not scope_queryset_for_user(
                                Repository.objects.filter(pk=source.pk), user, 'repositories', 'read',
                            ).exists():
                                raise PermissionDenied('Dependency source repository access has changed.')
                            build_repo = os.path.join(settings.REPOS_BASE_PATH, 'build-repo')
                            result = subprocess.run(
                                ['ostree', 'pull-local', f'--repo={build_repo}', source.repo_path, dep['ref']],
                                capture_output=True, text=True, timeout=600,
                            )
                            if result.returncode:
                                raise DependencyCheckError(result.stderr.strip())
                            revision = subprocess.run(
                                ['ostree', 'rev-parse', f'--repo={build_repo}', dep['ref']],
                                capture_output=True, text=True, timeout=30,
                            )
                            if revision.returncode:
                                raise DependencyCheckError(revision.stderr.strip())
                            ext.commit_hash = revision.stdout.strip()
                            ext.status = 'pulled'
                            ext.save(update_fields=['commit_hash', 'status'])
                            publish_external_ref_task(ext.pk)
                        else:
                            ext.remote = FlatpakRemote.objects.get(pk=dep['upstream'][0]['id'], is_active=True)
                            ext.save(update_fields=['remote'])
                            pull_external_ref_task(ext.pk)
                        verify(ext, 'published')

                    step(f"Import {dep['ref']} into {root.name}", import_dependency)
                    imported[key] = ext

            # All dependency imports finish before any chain promotion begins.
            for dep in plan['missing_dependencies']:
                for index in dep['required_by']:
                    item = items[index]
                    root_id = plan['chosen_roots'][str(item['source_repo_id'])]
                    ext = imported.get((root_id, dep['ref']))
                    if ext is None:
                        continue
                    version = ext.versions.get(commit_hash=ext.commit_hash, status='published')
                    route_ids = (
                        ancestors(repos[item['source_repo_id']], repos) |
                        ancestors(repos[item['target_repo_id']], repos)
                    )
                    route = dependency_order({
                        repo_id: {p.pk for p in repos[repo_id].parent_repos.all()} & route_ids
                        for repo_id in route_ids
                    })
                    for repo_id in route:
                        target = repos[repo_id]
                        if target.pk == root_id:
                            continue

                        def promote_dependency(target=target, ext=ext, version=version):
                            from apps.flatpak.views import get_available_external_ref_promotion_targets, _scope_published_queryset

                            if not _scope_published_queryset(
                                Repository.objects.filter(pk=target.pk), user,
                                'promotion', 'externals', 'promote',
                            ).exists() or not _scope_published_queryset(
                                ExternalRef.objects.filter(pk=ext.pk), user,
                                'promotion', 'externals', 'promote',
                            ).exists():
                                raise PermissionDenied('Dependency promotion permission is required.')

                            if dep['ref'] in read_refs(target):
                                result = subprocess.run(
                                    ['ostree', 'rev-parse', f'--repo={target.repo_path}', dep['ref']],
                                    capture_output=True, text=True, timeout=30,
                                )
                                if result.returncode:
                                    raise DependencyCheckError(result.stderr.strip())
                                if result.stdout.strip() == version.commit_hash:
                                    promotion, _ = ExternalRefPromotion.objects.get_or_create(
                                        external_ref=ext, external_ref_version=version, target_repo=target,
                                        defaults=dict(promoted_by=user, status='promoted', workflow=workflow),
                                    )
                                    if promotion.status in ('pending', 'promoting') and promotion.workflow_id != pk:
                                        raise DependencyCheckError('Another workflow owns this dependency promotion.')
                                    promotion.status = 'promoted'
                                    promotion.save(update_fields=['status'])
                                    return
                            if target.pk not in {
                                r.pk for r in get_available_external_ref_promotion_targets(ext, version)
                            }:
                                raise DependencyCheckError(f'{target.name}: dependency chain prerequisites are not met.')
                            promotion, created = ExternalRefPromotion.objects.get_or_create(
                                external_ref=ext, external_ref_version=version,
                                target_repo=target,
                                defaults=dict(promoted_by=user, status='pending', workflow=workflow),
                            )
                            if not created:
                                if promotion.status != 'failed':
                                    raise DependencyCheckError('Another workflow owns this dependency promotion.')
                                promotion.status = 'pending'
                                promotion.workflow = workflow
                                promotion.promoted_by = user
                                promotion.error_message = ''
                                promotion.completed_at = None
                                promotion.save()
                            promote_external_ref_task(promotion.pk, workflow_id=pk)
                            verify(promotion, 'promoted')

                        step(f"Promote {dep['ref']} to {target.name}", promote_dependency)

        # Recheck on disk after imports; never treat merely queued content as present.
        current_plan = inspect_dependencies(user, items, probe_upstream=False)
        unresolved = [
            dep for dep in current_plan['missing_dependencies']
            if not any(not r['related'] and r['id'] in plan['accepted_repository_ids']
                       for r in dep['repositories'])
        ]
        if unresolved and plan['dependency_policy'] != 'ignore':
            raise DependencyCheckError('Dependencies still missing: ' + ', '.join(d['ref'] for d in unresolved))

        for index in current_plan['execution_order']:
            item = items[index]

            def promote_item(item=item):
                # Revalidate permission and target eligibility just before dispatch.
                resolve_items(user, [item], check_targets=False)
                if item['kind'] == 'external':
                    promotion = ExternalRefPromotion.objects.get(pk=item['promotion_id'])
                    task = promote_external_ref_task
                else:
                    model = Promotion if item['kind'] == 'build' else BstPromotion
                    promotion = model.objects.get(pk=item['promotion_id'])
                    task = promote_build_task if item['kind'] == 'build' else promote_bst_task
                if promotion.status != 'pending':
                    raise DependencyCheckError(f'Promotion changed to {promotion.status} during the workflow.')
                task(promotion.pk, workflow_id=pk)
                verify(promotion, 'promoted')
                workflow.steps[-1]['promotion_id'] = promotion.pk
                workflow.steps[-1]['kind'] = item['kind']

            step(
                f"Promote {', '.join(item['refs'])} to {repos[item['target_repo_id']].name}",
                promote_item,
            )
        workflow.status = 'completed'
        workflow.save(update_fields=['status', 'updated_at'])
    except (DependencyCheckError, subprocess.SubprocessError, OSError, ValueError,
            PermissionDenied, ValidationError, ExternalRefVersion.DoesNotExist,
            FlatpakRemote.DoesNotExist, Promotion.DoesNotExist, ExternalRefPromotion.DoesNotExist,
            BstPromotion.DoesNotExist, Repository.DoesNotExist, Build.DoesNotExist,
            IntegrityError, KeyError) as exc:
        logger.exception('Promotion workflow %s failed', pk)
        fail_workflow(workflow, exc)
