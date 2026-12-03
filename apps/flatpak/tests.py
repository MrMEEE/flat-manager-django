import os
import shutil
import tempfile
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase, override_settings

from apps.flatpak.models import GPGKey, Repository

User = get_user_model()


class ExternalDependencyMetadataTests(SimpleTestCase):
    @patch('apps.flatpak.utils.promotion_dependencies.subprocess.run')
    def test_repository_inspection_timeout_is_a_dependency_error(self, run):
        import subprocess
        from apps.flatpak.utils.promotion_dependencies import DependencyCheckError, read_refs
        run.side_effect = subprocess.TimeoutExpired('ostree', 30)
        with self.assertRaises(DependencyCheckError):
            read_refs(Repository(name='unavailable'))

    def test_sdk_declared_as_runtime_is_retained(self):
        from apps.flatpak.tasks import _extract_dependency_refs_from_metadata

        metadata = (
            '[Application]\n'
            'runtime=org.freedesktop.Sdk/x86_64/26.08\n'
            'sdk=org.freedesktop.Sdk/x86_64/26.08\n'
        )
        self.assertEqual(
            _extract_dependency_refs_from_metadata(metadata, 'app/org.gnu.emacs/x86_64/stable'),
            ['runtime/org.freedesktop.Sdk/x86_64/26.08'],
        )

    def test_build_sdk_is_not_added_to_runtime_dependencies(self):
        from apps.flatpak.tasks import _extract_dependency_refs_from_metadata

        metadata = (
            '[Application]\n'
            'runtime=org.freedesktop.Platform/x86_64/26.08\n'
            'sdk=org.freedesktop.Sdk/x86_64/26.08\n'
        )
        self.assertEqual(
            _extract_dependency_refs_from_metadata(metadata, 'app/org.example.App/x86_64/stable'),
            ['runtime/org.freedesktop.Platform/x86_64/26.08'],
        )

    @patch('apps.flatpak.tasks._read_remote_metadata')
    def test_build_baseapp_is_not_collected_as_runtime_dependency(self, read_metadata):
        from apps.flatpak.tasks import _collect_external_ref_dependencies

        app_ref = 'app/com.visualstudio.code/x86_64/stable'
        runtime_ref = 'runtime/org.freedesktop.Sdk/x86_64/26.08'
        read_metadata.side_effect = [
            (
                '[Application]\n'
                'runtime=org.freedesktop.Sdk/x86_64/26.08\n'
                'base=app/org.electronjs.Electron2.BaseApp/x86_64/26.08\n',
                app_ref,
            ),
            ('[Runtime]\nname=org.freedesktop.Sdk\n', runtime_ref),
        ]
        snapshot = _collect_external_ref_dependencies('flathub', app_ref)
        self.assertEqual(snapshot['direct'], [runtime_ref])
        self.assertEqual(snapshot['all'], [runtime_ref])
        self.assertEqual(read_metadata.call_count, 2)

    @patch('apps.flatpak.tasks._read_remote_metadata')
    def test_sdk_runtime_is_included_in_dependency_snapshot(self, read_metadata):
        from apps.flatpak.tasks import _collect_external_ref_dependencies

        root_ref = 'app/org.gnu.emacs/x86_64/stable'
        runtime_ref = 'runtime/org.freedesktop.Sdk/x86_64/26.08'
        read_metadata.side_effect = [
            ('[Application]\nruntime=org.freedesktop.Sdk/x86_64/26.08\n', root_ref),
            ('[Runtime]\nname=org.freedesktop.Sdk\n', runtime_ref),
        ]
        snapshot = _collect_external_ref_dependencies('flathub', root_ref)
        self.assertEqual(snapshot['direct'], [runtime_ref])
        self.assertEqual(snapshot['all'], [runtime_ref])
        self.assertEqual(snapshot['graph'][root_ref], [runtime_ref])
        self.assertEqual(snapshot['errors'], [])
        read_metadata.assert_any_call('flathub', runtime_ref)


class PromotionDependencyControlTests(TestCase):
    def setUp(self):
        from apps.flatpak.models import Build, ExternalRef, ExternalRefVersion, FlatpakRemote, Package

        self.user = User.objects.create_superuser(username='promotion-admin', password='test')
        self.client.force_login(self.user)
        self.root = Repository.objects.create(name='root')
        self.source = Repository.objects.create(name='testing')
        self.source.parent_repos.add(self.root)
        self.target = Repository.objects.create(name='stable')
        self.target.parent_repos.add(self.source)
        self.other = Repository.objects.create(name='unrelated')
        self.remote, _ = FlatpakRemote.objects.get_or_create(
            name='flathub', defaults=dict(url='https://dl.flathub.org/repo/', is_active=True),
        )
        self.disabled = FlatpakRemote.objects.create(name='disabled', url='https://example.com/', is_active=False)
        self.runtime = 'runtime/org.freedesktop.Sdk/x86_64/26.08'
        self.app = 'app/org.gnu.emacs/x86_64/stable'
        self.external = ExternalRef.objects.create(
            repository=self.source, remote=self.remote, ref=self.app, status='published', commit_hash='a' * 64,
        )
        self.version = ExternalRefVersion.objects.create(
            external_ref=self.external, ref=self.app, commit_hash='a' * 64, status='published',
        )
        package = Package.objects.create(
            repository=self.root, package_id='org.example.App', package_name='App', arch='x86_64', branch='stable',
        )
        self.build = Build.objects.create(package=package, build_number=1, status='published', commit_hash='c' * 64)
        self.refs = {r.pk: set() for r in (self.root, self.source, self.target, self.other)}
        self.refs[self.source.pk].add(self.app)
        self.metadata = '[Application]\nruntime=org.freedesktop.Sdk/x86_64/26.08\n'
        refs_patch = patch('apps.flatpak.utils.promotion_dependencies.read_refs', side_effect=lambda repo: self.refs[repo.pk])
        metadata_patch = patch(
            'apps.flatpak.utils.promotion_dependencies.read_metadata',
            side_effect=lambda path, revision: '[Runtime]\nname=org.freedesktop.Sdk\n' if revision in (self.runtime, 'b' * 64) else self.metadata,
        )
        upstream_patch = patch(
            'apps.flatpak.tasks._read_remote_metadata',
            side_effect=lambda remote, ref: ('[Runtime]\nname=org.freedesktop.Sdk\n', ref),
        )
        for patcher in (refs_patch, metadata_patch, upstream_patch):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.item = dict(
            kind='external', id=self.external.pk, external_ref_version_id=self.version.pk,
            target_repo_id=self.target.pk,
        )

    def test_dependency_in_destination_needs_no_dialog(self):
        from apps.flatpak.promotion_workflows import workflow_plan
        self.refs[self.target.pk].add(self.runtime)
        plan = workflow_plan(self.user, {'items': [self.item]})
        self.assertEqual(plan['missing_dependencies'], [])

    def test_build_baseapp_does_not_block_promotion_when_runtime_is_present(self):
        from apps.flatpak.promotion_workflows import workflow_plan

        self.metadata += 'base=app/org.electronjs.Electron2.BaseApp/x86_64/26.08\n'
        self.refs[self.target.pk].add(self.runtime)
        plan = workflow_plan(self.user, {'items': [self.item]})
        self.assertEqual(plan['missing_dependencies'], [])
        self.assertEqual(plan['required_refs']['0'], [self.runtime])

    def test_same_batch_runtime_is_promoted_before_application(self):
        from apps.flatpak.models import ExternalRef, ExternalRefVersion
        from apps.flatpak.promotion_workflows import workflow_plan
        runtime = ExternalRef.objects.create(repository=self.source, ref=self.runtime, status='published', commit_hash='b' * 64)
        version = ExternalRefVersion.objects.create(external_ref=runtime, ref=self.runtime, commit_hash='b' * 64, status='published')
        runtime_item = dict(kind='external', id=runtime.pk, external_ref_version_id=version.pk, target_repo_id=self.target.pk)
        plan = workflow_plan(self.user, {'items': [self.item, runtime_item]})
        self.assertEqual(plan['missing_dependencies'], [])
        self.assertEqual(plan['execution_order'], [1, 0])

    @patch('apps.flatpak.tasks.promotion_workflow_task.delay')
    def test_unrelated_repository_requires_explicit_acceptance(self, dispatch):
        from apps.flatpak.promotion_workflows import create_workflow
        from django.core.exceptions import ValidationError
        self.refs[self.other.pk].add(self.runtime)
        with self.assertRaises(ValidationError):
            create_workflow(self.user, {'items': [self.item]})
        dispatch.assert_not_called()
        workflow = create_workflow(self.user, {
            'items': [self.item], 'dependency_policy': 'accept',
            'accepted_repository_ids': [self.other.pk],
        })
        self.assertEqual(workflow.plan['accepted_repository_ids'], [self.other.pk])

    def test_parent_presence_does_not_satisfy_destination(self):
        from apps.flatpak.promotion_workflows import workflow_plan
        self.refs[self.root.pk].add(self.runtime)
        plan = workflow_plan(self.user, {'items': [self.item]})
        dependency = plan['missing_dependencies'][0]
        self.assertEqual(dependency['repositories'], [dict(id=self.root.pk, name='root', related=True)])
        self.assertEqual(dependency['upstream'], [dict(id=self.remote.pk, name='flathub')])
        self.assertEqual(plan['import_roots'][self.source.pk], [dict(id=self.root.pk, name='root')])

    @patch('apps.flatpak.tasks.promote_build_task.delay')
    @patch('apps.flatpak.tasks.promote_external_ref_task.delay')
    @patch('apps.flatpak.tasks.promotion_workflow_task.delay')
    def test_token_api_blocks_both_content_kinds_without_override(self, workflow_dispatch, external_dispatch, build_dispatch):
        external_response = self.client.post(
            f'/api/external-refs/{self.external.pk}/promote/',
            {'target_repo_id': self.target.pk}, content_type='application/json',
        )
        build_response = self.client.post(
            f'/api/builds/{self.build.pk}/promote/',
            {'target_repo_id': self.source.pk}, content_type='application/json',
        )
        self.assertEqual(external_response.status_code, 400)
        self.assertEqual(build_response.status_code, 400)
        self.assertIn('missing_dependencies', external_response.json())
        self.assertIn('missing_dependencies', build_response.json())
        external_dispatch.assert_not_called()
        build_dispatch.assert_not_called()
        workflow_dispatch.assert_not_called()
        response = self.client.post(
            f'/api/external-refs/{self.external.pk}/promote/',
            {'target_repo_id': self.target.pk, 'allow_missing_dependencies': True},
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 202, response.content)
        workflow_dispatch.assert_called_once_with(response.json()['workflow_id'])

    def test_malformed_request_and_metadata_fail_explicitly(self):
        from apps.flatpak.promotion_workflows import workflow_plan
        from apps.flatpak.utils.promotion_dependencies import DependencyCheckError
        response = self.client.post('/api/promotion-workflows/check/', [], content_type='application/json')
        self.assertEqual(response.status_code, 400)
        with patch('apps.flatpak.utils.promotion_dependencies.read_metadata', return_value='not metadata'):
            with self.assertRaises(DependencyCheckError):
                workflow_plan(self.user, {'items': [self.item]})

    @patch('apps.flatpak.tasks._read_remote_metadata', return_value=('[Runtime]\nname=org.freedesktop.Sdk\n', 'runtime/org.freedesktop.Sdk/x86_64/26.08'))
    def test_only_enabled_upstreams_are_probed(self, upstream):
        from apps.flatpak.promotion_workflows import workflow_plan
        workflow_plan(self.user, {'items': [self.item]})
        upstream.assert_called_once_with('flathub', self.runtime)

    @patch('apps.flatpak.tasks.promotion_workflow_task.delay')
    def test_multiple_roots_require_selection_and_other_parent_content(self, dispatch):
        from apps.flatpak.promotion_workflows import create_workflow
        from django.core.exceptions import ValidationError
        self.source.parent_repos.add(self.other)
        with self.assertRaises(ValidationError):
            create_workflow(self.user, {'items': [self.item], 'dependency_policy': 'import'})
        data = dict(items=[self.item], dependency_policy='import', import_roots={str(self.source.pk): self.root.pk})
        with self.assertRaises(ValidationError):
            create_workflow(self.user, data)
        self.refs[self.other.pk].add(self.runtime)
        workflow = create_workflow(self.user, data)
        self.assertEqual(workflow.plan['chosen_roots'], {str(self.source.pk): self.root.pk})

    @patch('apps.flatpak.tasks.promotion_workflow_task.delay')
    def test_existing_external_cannot_be_imported_outside_sync_scope(self, dispatch):
        from apps.flatpak.models import ExternalRef, Organisation, PromotionWorkflow
        from apps.flatpak.promotion_workflows import create_workflow
        from django.core.exceptions import PermissionDenied
        allowed = Organisation.objects.create(name='Allowed')
        forbidden = Organisation.objects.create(name='Forbidden')
        self.root.organisations.add(allowed)
        external = ExternalRef.objects.create(repository=self.root, ref=self.runtime, status='pending')
        external.organisations.add(forbidden)
        with patch.object(User, 'permission_organisation_ids', side_effect=lambda resource, action: [allowed.pk] if (resource, action) == ('externals', 'sync') else None):
            with self.assertRaises(PermissionDenied):
                create_workflow(self.user, {
                    'items': [self.item], 'dependency_policy': 'import', 'organisation_id': allowed.pk,
                })
        self.assertEqual(list(external.organisations.all()), [forbidden])
        self.assertFalse(PromotionWorkflow.objects.exists())
        dispatch.assert_not_called()

    @patch('apps.flatpak.tasks.promotion_workflow_task.delay')
    def test_broker_failure_fails_workflow_and_reservations(self, dispatch):
        from kombu.exceptions import OperationalError
        from apps.flatpak.models import ExternalRefPromotion, PromotionWorkflow
        dispatch.side_effect = OperationalError('Broker unavailable')
        response = self.client.post('/api/promotion-workflows/', {
            'items': [self.item], 'dependency_policy': 'ignore',
        }, content_type='application/json')
        self.assertEqual(response.status_code, 503)
        self.assertEqual(PromotionWorkflow.objects.get().status, 'failed')
        self.assertEqual(ExternalRefPromotion.objects.get().status, 'failed')

    @patch('apps.flatpak.tasks.promote_external_ref_task.delay')
    @patch('apps.flatpak.tasks.promotion_workflow_task.delay')
    def test_workflow_owned_retry_is_rejected_without_changing_status(self, dispatch, retry):
        from apps.flatpak.models import ExternalRefPromotion
        from apps.flatpak.promotion_workflows import create_workflow
        workflow = create_workflow(self.user, {'items': [self.item], 'dependency_policy': 'ignore'})
        promotion = ExternalRefPromotion.objects.get(pk=workflow.plan['items'][0]['promotion_id'])
        response = self.client.post(f'/external-promotions/{promotion.pk}/retry/')
        self.assertEqual(response.status_code, 409)
        promotion.refresh_from_db()
        self.assertEqual(promotion.status, 'pending')
        retry.assert_not_called()

    @patch('apps.flatpak.tasks.promotion_workflow_task.delay')
    def test_failed_built_runtime_stops_external_in_the_same_batch(self, dispatch):
        from apps.flatpak.models import Build, Promotion, ExternalRefPromotion
        from apps.flatpak.promotion_workflows import create_workflow
        from apps.flatpak.utils.promotion_execution import execute_workflow
        runtime = Build.objects.create(package=self.build.package, build_number=2, status='published', commit_hash='b' * 64)
        runtime.package.branch = '26.08'
        runtime.package.save()
        Promotion.objects.create(build=runtime, package=runtime.package, target_repo=self.source, status='promoted')
        item = dict(kind='build', id=runtime.pk, target_repo_id=self.target.pk)
        workflow = create_workflow(self.user, {'items': [self.item, item]})
        self.assertEqual(workflow.plan['execution_order'], [1, 0])
        def fail_runtime(pk, workflow_id=None):
            Promotion.objects.filter(pk=pk).update(status='failed', error_message='Copy failed')
        with patch('apps.flatpak.tasks.promote_build_task', side_effect=fail_runtime), \
                patch('apps.flatpak.tasks.promote_external_ref_task') as application:
            execute_workflow(workflow.pk)
        workflow.refresh_from_db()
        self.assertEqual(workflow.status, 'failed')
        self.assertEqual(workflow.steps[0]['status'], 'failed')
        application.assert_not_called()
        self.assertEqual(ExternalRefPromotion.objects.get(pk=workflow.plan['items'][0]['promotion_id']).status, 'failed')

    @patch('apps.flatpak.tasks.send_promotion_status_update')
    @patch('apps.flatpak.utils.ostree.update_repo_metadata', return_value={'success': True})
    @patch('apps.flatpak.tasks.os.path.exists', return_value=True)
    @patch('apps.flatpak.tasks.subprocess.run')
    def test_built_runtime_copies_pinned_commit_with_runtime_ref(self, run, exists, metadata, notify):
        import subprocess
        from apps.flatpak.models import Build, Promotion, PromotionWorkflow
        from apps.flatpak.tasks import promote_build_task
        from django.conf import settings
        runtime = Build.objects.create(package=self.build.package, build_number=2, status='published', commit_hash='b' * 64)
        runtime.package.branch = '26.08'
        runtime.package.save()
        workflow = PromotionWorkflow.objects.create(created_by=self.user)
        promotion = Promotion.objects.create(build=runtime, package=runtime.package, target_repo=self.source, workflow=workflow)
        run.return_value = subprocess.CompletedProcess([], 0, stdout='', stderr='')
        promote_build_task(promotion.pk, workflow_id=workflow.pk)
        promotion.refresh_from_db()
        self.assertEqual(promotion.status, 'promoted', promotion.error_message)
        run.assert_any_call(
            ['ostree', 'pull-local', f'--repo={self.source.repo_path}', os.path.join(settings.REPOS_BASE_PATH, 'build-repo'), runtime.commit_hash],
            capture_output=True, text=True, timeout=300,
        )
        run.assert_any_call(
            ['ostree', 'refs', f'--repo={self.source.repo_path}', '--force', f'--create={self.runtime}', runtime.commit_hash],
            capture_output=True, text=True, timeout=30,
        )

    @patch('apps.flatpak.tasks.promotion_workflow_task.delay')
    def test_import_publishes_at_root_and_promotes_through_source_and_target(self, dispatch):
        from apps.flatpak.models import ExternalRef, ExternalRefPromotion, ExternalRefVersion
        from apps.flatpak.promotion_workflows import create_workflow
        from apps.flatpak.utils.promotion_execution import execute_workflow

        workflow = create_workflow(self.user, {'items': [self.item], 'dependency_policy': 'import'})

        def pull(pk):
            ext = ExternalRef.objects.get(pk=pk)
            ext.status = 'published'
            ext.commit_hash = 'b' * 64
            ext.save()
            ExternalRefVersion.objects.create(external_ref=ext, ref=ext.ref, commit_hash=ext.commit_hash, status='published')
            self.refs[ext.repository_id].add(ext.ref)

        def promote(pk, workflow_id=None):
            promotion = ExternalRefPromotion.objects.get(pk=pk)
            self.refs[promotion.target_repo_id].add(promotion.external_ref.ref)
            promotion.status = 'promoted'
            promotion.save()

        with patch('apps.flatpak.utils.promotion_execution.read_refs', side_effect=lambda repo: self.refs[repo.pk]), \
                patch('apps.flatpak.tasks.pull_external_ref_task', side_effect=pull), \
                patch('apps.flatpak.tasks.promote_external_ref_task', side_effect=promote):
            execute_workflow(workflow.pk)
        workflow.refresh_from_db()
        self.assertEqual(workflow.status, 'completed', workflow.error_message)
        self.assertEqual(len(workflow.steps), 4)
        self.assertTrue(all(step['status'] == 'completed' for step in workflow.steps))
        for repository in (self.root, self.source, self.target):
            self.assertIn(self.runtime, self.refs[repository.pk])

    @patch('apps.flatpak.tasks.promotion_workflow_task.delay')
    def test_failed_import_stops_application_promotion(self, dispatch):
        from apps.flatpak.models import ExternalRef, ExternalRefPromotion
        from apps.flatpak.promotion_workflows import create_workflow
        from apps.flatpak.utils.promotion_execution import execute_workflow
        workflow = create_workflow(self.user, {'items': [self.item], 'dependency_policy': 'import'})

        def fail_import(pk):
            ExternalRef.objects.filter(pk=pk).update(status='failed', error_message='Upstream unavailable')

        with patch('apps.flatpak.utils.promotion_execution.read_refs', side_effect=lambda repo: self.refs[repo.pk]), \
                patch('apps.flatpak.tasks.pull_external_ref_task', side_effect=fail_import), \
                patch('apps.flatpak.tasks.promote_external_ref_task') as promote:
            execute_workflow(workflow.pk)
        workflow.refresh_from_db()
        self.assertEqual(workflow.status, 'failed')
        self.assertEqual(workflow.steps[0]['status'], 'failed')
        self.assertIn('Upstream unavailable', workflow.error_message)
        promote.assert_not_called()
        self.assertEqual(ExternalRefPromotion.objects.get(pk=workflow.plan['items'][0]['promotion_id']).status, 'failed')

    @patch('apps.flatpak.tasks.promotion_workflow_task.delay')
    def test_existing_dependency_content_records_chain_prerequisites(self, dispatch):
        import subprocess
        from apps.flatpak.models import ExternalRefPromotion
        from apps.flatpak.promotion_workflows import create_workflow
        from apps.flatpak.utils.promotion_execution import execute_workflow
        self.refs[self.root.pk].add(self.runtime)
        self.refs[self.source.pk].add(self.runtime)
        workflow = create_workflow(self.user, {'items': [self.item], 'dependency_policy': 'import'})

        def promote(pk, workflow_id=None):
            promotion = ExternalRefPromotion.objects.get(pk=pk)
            self.refs[promotion.target_repo_id].add(promotion.external_ref.ref)
            promotion.status = 'promoted'
            promotion.save()

        with patch('apps.flatpak.utils.promotion_execution.read_refs', side_effect=lambda repo: self.refs[repo.pk]), \
                patch('apps.flatpak.utils.promotion_execution.subprocess.run', return_value=subprocess.CompletedProcess([], 0, stdout='b' * 64, stderr='')), \
                patch('apps.flatpak.tasks.pull_external_ref_task') as pull, \
                patch('apps.flatpak.tasks.promote_external_ref_task', side_effect=promote) as copy:
            execute_workflow(workflow.pk)
        workflow.refresh_from_db()
        self.assertEqual(workflow.status, 'completed', workflow.error_message)
        self.assertEqual(copy.call_count, 2)
        pull.assert_not_called()
        prerequisite = ExternalRefPromotion.objects.get(external_ref__ref=self.runtime, target_repo=self.source)
        self.assertEqual(prerequisite.status, 'promoted')

    @patch('apps.flatpak.tasks.promotion_workflow_task.delay')
    def test_revoked_import_permission_stops_queued_work(self, dispatch):
        from apps.flatpak.models import ExternalRef, ExternalRefPromotion
        from apps.flatpak.promotion_workflows import create_workflow
        from apps.flatpak.utils.promotion_execution import execute_workflow
        workflow = create_workflow(self.user, {'items': [self.item], 'dependency_policy': 'import'})
        with patch.object(User, 'permission_organisation_ids', side_effect=lambda resource, action: [] if (resource, action) == ('externals', 'sync') else None), \
                patch('apps.flatpak.tasks.promote_external_ref_task') as promote:
            execute_workflow(workflow.pk)
        workflow.refresh_from_db()
        self.assertEqual(workflow.status, 'failed')
        self.assertFalse(ExternalRef.objects.filter(ref=self.runtime).exists())
        self.assertEqual(ExternalRefPromotion.objects.get(pk=workflow.plan['items'][0]['promotion_id']).status, 'failed')
        promote.assert_not_called()


class RepositoryUpdateGPGKeyTests(TestCase):
    """Changing a repository's GPG key in the edit form must update the on-disk
    public key file, the OSTree signing config and re-sign the repository."""

    def setUp(self):
        self.repos_base = tempfile.mkdtemp(prefix='fmd-test-repos-')
        self.addCleanup(shutil.rmtree, self.repos_base, ignore_errors=True)
        settings_override = override_settings(REPOS_BASE_PATH=self.repos_base)
        settings_override.enable()
        self.addCleanup(settings_override.disable)

        self.admin = User.objects.create_superuser(username='repo-admin', password='test')
        self.client.force_login(self.admin)
        self.key_a = GPGKey.objects.create(
            name='Key A', email='a@example.com', key_id='AAAAAAAAAAAAAAAA',
            fingerprint='A' * 40, public_key='PUBLIC KEY A', private_key='secret a')
        self.key_b = GPGKey.objects.create(
            name='Key B', email='b@example.com', key_id='BBBBBBBBBBBBBBBB',
            fingerprint='B' * 40, public_key='PUBLIC KEY B', private_key='secret b')
        self.repo = Repository.objects.create(name='Test Repo')
        os.makedirs(self.repo.repo_path)
        self.key_file = os.path.join(self.repos_base, 'Test-Repo.gpg')

    def _post_edit(self, gpg_key):
        return self.client.post(f'/repos/{self.repo.pk}/edit/', {
            'name': self.repo.name,
            'collection_id': '',
            'description': '',
            'gpg_key': gpg_key.pk if gpg_key else '',
        })

    def _read_key_file(self):
        with open(self.key_file) as fh:
            return fh.read()

    @patch('apps.flatpak.views.update_repo_metadata', return_value={'success': True})
    @patch('apps.flatpak.views.subprocess.run')
    def test_assigning_key_writes_public_key_and_resigns(self, run, update_metadata):
        response = self._post_edit(self.key_a)

        self.assertEqual(response.status_code, 302, response.content)
        self.repo.refresh_from_db()
        self.assertEqual(self.repo.gpg_key, self.key_a)
        self.assertEqual(self._read_key_file(), 'PUBLIC KEY A')
        run.assert_any_call(
            ['ostree', 'config', 'set', '--repo', self.repo.repo_path,
             'core.gpg-sign', self.key_a.key_id],
            capture_output=True, text=True,
        )
        update_metadata.assert_called_once_with(
            self.repo.repo_path, gpg_key=self.key_a, generate_deltas=True)

    @patch('apps.flatpak.views.update_repo_metadata', return_value={'success': True})
    @patch('apps.flatpak.views.subprocess.run')
    def test_switching_key_rewrites_public_key(self, run, update_metadata):
        self.repo.gpg_key = self.key_a
        self.repo.save()
        with open(self.key_file, 'w') as fh:
            fh.write('PUBLIC KEY A')

        self._post_edit(self.key_b)

        self.assertEqual(self._read_key_file(), 'PUBLIC KEY B')
        update_metadata.assert_called_once_with(
            self.repo.repo_path, gpg_key=self.key_b, generate_deltas=True)

    @patch('apps.flatpak.views.update_repo_metadata', return_value={'success': True})
    @patch('apps.flatpak.views.subprocess.run')
    def test_removing_key_deletes_public_key_file(self, run, update_metadata):
        self.repo.gpg_key = self.key_a
        self.repo.save()
        with open(self.key_file, 'w') as fh:
            fh.write('PUBLIC KEY A')

        self._post_edit(None)

        self.assertFalse(os.path.exists(self.key_file))
        run.assert_any_call(
            ['ostree', 'config', 'delete', '--repo', self.repo.repo_path, 'core.gpg-sign'],
            capture_output=True, text=True,
        )
        update_metadata.assert_called_once_with(
            self.repo.repo_path, gpg_key=None, generate_deltas=True)

    @patch('apps.flatpak.views.update_repo_metadata', return_value={'success': True})
    @patch('apps.flatpak.views.subprocess.run')
    def test_unchanged_key_does_not_resign(self, run, update_metadata):
        self.repo.gpg_key = self.key_a
        self.repo.save()

        self._post_edit(self.key_a)

        update_metadata.assert_not_called()
        self.assertFalse(os.path.exists(self.key_file))
