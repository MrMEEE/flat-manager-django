"""Dependency preflight and execution planning for published Flatpak content."""
import os
import subprocess
import configparser

from django.conf import settings
from django.core.exceptions import PermissionDenied, ValidationError

from apps.flatpak.models import Build, ExternalRef, FlatpakRemote, Repository
from apps.users.mixins import scope_queryset_for_user


class DependencyCheckError(Exception):
    def __init__(self, message):
        super().__init__(message)
        self.plan = {}


def read_refs(repository):
    try:
        result = subprocess.run(
            ['ostree', 'refs', f'--repo={repository.repo_path}'],
            capture_output=True, text=True, timeout=30,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise DependencyCheckError(f'Cannot inspect repository {repository.name}: {exc}') from exc
    if result.returncode:
        raise DependencyCheckError(
            f"Cannot inspect repository {repository.name}: {result.stderr.strip()}"
        )
    return {ref.strip() for ref in result.stdout.splitlines()
            if ref.startswith(('app/', 'runtime/'))}


def read_metadata(repo_path, revision):
    try:
        result = subprocess.run(
            ['ostree', 'cat', f'--repo={repo_path}', revision, '/metadata'],
            capture_output=True, text=True, timeout=30,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise DependencyCheckError(f'Cannot read published metadata for {revision}: {exc}') from exc
    if result.returncode or not result.stdout.strip():
        raise DependencyCheckError(
            f"Cannot read published metadata for {revision}: {result.stderr.strip()}"
        )
    return result.stdout


def build_ref(build, metadata):
    parsed = configparser.ConfigParser(interpolation=None)
    try:
        parsed.read_string(metadata)
    except configparser.Error as exc:
        raise DependencyCheckError(f'Invalid published build metadata: {exc}') from exc
    section = 'Application' if parsed.has_section('Application') else 'Runtime'
    if not parsed.has_section(section):
        raise DependencyCheckError('Published build has neither Application nor Runtime metadata.')
    kind = 'app' if section == 'Application' else 'runtime'
    name = parsed.get(section, 'name', fallback=build.package.package_id)
    return f'{kind}/{name}/{build.package.arch}/{build.package.branch}'


def ancestors(repository, repositories, visiting=None):
    visiting = set() if visiting is None else visiting
    if repository.pk in visiting:
        raise DependencyCheckError('Repository chain contains a cycle.')
    result = {repository.pk}
    for parent in repository.parent_repos.all():
        if parent.pk not in repositories:
            raise DependencyCheckError(f"Required parent repository {parent.name} is not active or accessible.")
        result.update(ancestors(repositories[parent.pk], repositories, visiting | {repository.pk}))
    return result


def resolve_items(user, raw_items, check_targets=True):
    from apps.flatpak.views import (
        _has_scoped_permission, _scope_published_queryset,
        get_available_bst_promotion_targets, get_available_external_ref_promotion_targets,
        get_available_promotion_targets,
    )

    if not isinstance(raw_items, list) or not raw_items or len(raw_items) > 500:
        raise ValidationError('Supply between 1 and 500 promotion items.')
    items = []
    seen = set()
    for raw in raw_items:
        if not isinstance(raw, dict) or raw.get('kind') not in ('build', 'external', 'bst'):
            raise ValidationError('Each promotion item requires kind: build, external or bst.')
        try:
            item_id = int(raw['id'])
            target_id = int(raw['target_repo_id'])
        except (KeyError, TypeError, ValueError):
            raise ValidationError('Each promotion item requires numeric id and target_repo_id.')
        kind = raw['kind']
        resource = {'build': 'builds', 'external': 'externals', 'bst': 'buildstreams'}[kind]
        if not _has_scoped_permission(user, 'published_builds', 'promotion', resource, 'promote'):
            raise PermissionDenied()
        targets = _scope_published_queryset(
            Repository.objects.filter(is_active=True), user, 'promotion', resource, 'promote',
        )
        try:
            target = targets.get(pk=target_id)
            if kind == 'external':
                source = _scope_published_queryset(
                    ExternalRef.objects.all(), user, 'promotion', resource, 'promote',
                ).get(pk=item_id)
                versions = source.versions.filter(status='published')
                version_id = raw.get('external_ref_version_id')
                version = (versions.filter(pk=version_id).first() if version_id
                           else versions.order_by('-pulled_at', '-pk').first())
                if version is None:
                    raise ValidationError('No matching published External version.')
                ref, commit = version.ref, version.commit_hash
                source_repo = source.repository
                available = get_available_external_ref_promotion_targets(
                    source, version, ignore_promotion_id=raw.get('promotion_id') if not check_targets else None,
                )
                version_id = version.pk
                refs = [ref]
            else:
                relation = 'package__organisations' if kind == 'build' else 'bst_source__organisations'
                source = _scope_published_queryset(
                    Build.objects.filter(status='published'), user, 'promotion',
                    resource, 'promote', relation=relation,
                ).get(pk=item_id)
                if kind == 'build':
                    if not source.package_id:
                        raise ValidationError('This is not a Flatpak package build.')
                    package = source.package
                    source_repo = package.repository
                    metadata = read_metadata(
                        os.path.join(settings.REPOS_BASE_PATH, 'build-repo'), source.commit_hash,
                    )
                    refs = [build_ref(source, metadata)]
                    available = get_available_promotion_targets(
                        source, ignore_promotion_id=raw.get('promotion_id') if not check_targets else None,
                    )
                else:
                    if not source.bst_source_id:
                        raise ValidationError('This is not a BuildStream build.')
                    source_repo = source.bst_source.repository
                    refs = source.bst_source.produced_refs.splitlines()
                    if not refs:
                        raise DependencyCheckError('BuildStream build has no recorded produced refs.')
                    available = get_available_bst_promotion_targets(
                        source, ignore_promotion_id=raw.get('promotion_id') if not check_targets else None,
                    )
                commit = source.commit_hash
                version_id = None
            if target.pk not in {r.pk for r in available}:
                raise ValidationError(f'{target.name}: promotion prerequisites not met or already queued.')
        except (Repository.DoesNotExist, ExternalRef.DoesNotExist, Build.DoesNotExist):
            raise PermissionDenied('A promotion source or target is not accessible.')
        key = (kind, item_id, version_id, target_id)
        if key in seen:
            continue
        seen.add(key)
        items.append(dict(
            kind=kind, id=item_id, external_ref_version_id=version_id,
            target_repo_id=target_id, source_repo_id=source_repo.pk,
            source_repo_name=source_repo.name, target_repo_name=target.name,
            refs=refs, commit=commit,
        ))
    return items


def inspect_dependencies(user, items, probe_upstream=True) -> dict:
    from apps.flatpak.tasks import _extract_dependency_refs_from_metadata, _read_remote_metadata

    repositories = {
        repo.pk: repo for repo in scope_queryset_for_user(
            Repository.objects.filter(is_active=True).prefetch_related('parent_repos'),
            user, 'repositories', 'read',
        )
    }
    refs_by_repo = {pk: read_refs(repo) for pk, repo in repositories.items()}
    build_repo = os.path.join(settings.REPOS_BASE_PATH, 'build-repo')
    incoming = {}
    metadata_by_ref = {}
    required = {}
    for index, item in enumerate(items):
        if item['source_repo_id'] not in repositories or item['target_repo_id'] not in repositories:
            raise PermissionDenied('Source and target repository read access is required.')
        for ref in item['refs']:
            revision = item['commit'] if len(item['refs']) == 1 else ref
            if not revision:
                raise DependencyCheckError(f'{ref}: published commit is unknown.')
            key = (item['target_repo_id'], ref)
            if key in incoming:
                raise DependencyCheckError(f'{ref}: multiple batch items would overwrite the same destination ref.')
            metadata_by_ref[key] = read_metadata(build_repo, revision)
            incoming[(item['target_repo_id'], ref)] = index

    missing = {}
    edges = {index: set() for index in range(len(items))}
    remotes = list(FlatpakRemote.objects.filter(is_active=True).order_by('priority', 'pk'))
    upstream_metadata = {}
    upstream_sources = {}
    runtime_graph = {}
    for index, item in enumerate(items):
        target_id = item['target_repo_id']
        queue = list(item['refs'])
        visited = set()
        required[index] = set()
        while queue:
            ref = queue.pop(0)
            if ref in visited:
                continue
            if len(visited) >= 200:
                raise DependencyCheckError('Dependency traversal exceeded 200 refs.')
            visited.add(ref)
            metadata = metadata_by_ref.get((target_id, ref))
            if metadata is None:
                locations = sorted(
                    (pk for pk, refs in refs_by_repo.items() if ref in refs),
                    key=lambda pk: pk != target_id,
                )
                if locations:
                    metadata = read_metadata(repositories[locations[0]].repo_path, ref)
                else:
                    metadata = upstream_metadata.get(ref)
                    if metadata is None:
                        # An unavailable dependency is reported below by its parent.
                        continue
            parsed = configparser.ConfigParser(interpolation=None)
            try:
                parsed.read_string(metadata)
            except configparser.Error as exc:
                raise DependencyCheckError(f'Invalid metadata for {ref}: {exc}') from exc
            section = 'Application' if ref.startswith('app/') else 'Runtime'
            if not parsed.has_section(section):
                raise DependencyCheckError(f'{ref}: published metadata has no {section} section.')
            dependencies = _extract_dependency_refs_from_metadata(metadata, ref)
            runtime_graph[(target_id, ref)] = dependencies
            for dependency in dependencies:
                required[index].add(dependency)
                provider = incoming.get((target_id, dependency))
                if provider is not None and provider != index:
                    edges[index].add(provider)
                elif dependency not in refs_by_repo[target_id]:
                    key = (target_id, dependency)
                    if key not in missing:
                        related = ancestors(repositories[target_id], repositories)
                        for pk, repo in repositories.items():
                            if target_id in ancestors(repo, repositories):
                                related.add(pk)
                        locations = [
                            dict(id=pk, name=repositories[pk].name, related=pk in related)
                            for pk, refs in refs_by_repo.items() if dependency in refs
                        ]
                        available = []
                        if probe_upstream:
                            if dependency not in upstream_sources:
                                upstream_sources[dependency] = []
                                for remote in remotes:
                                    text, resolved = _read_remote_metadata(remote.name, dependency)
                                    if text and resolved == dependency:
                                        upstream_sources[dependency].append(dict(id=remote.pk, name=remote.name))
                                        upstream_metadata.setdefault(dependency, text)
                            available = upstream_sources[dependency]
                        missing[key] = dict(
                            ref=dependency, target_repo_id=target_id,
                            target_repo_name=repositories[target_id].name,
                            repositories=locations, upstream=available,
                            required_by=[],
                        )
                    missing[key]['required_by'].append(index)
                queue.append(dependency)

    roots = {}
    for item in items:
        source_ancestors = ancestors(repositories[item['source_repo_id']], repositories)
        roots[item['source_repo_id']] = [
            dict(id=pk, name=repositories[pk].name) for pk in sorted(source_ancestors)
            if not repositories[pk].parent_repos.exists()
        ]
    missing_keys = list(missing)
    missing_positions = {key: position for position, key in enumerate(missing_keys)}
    missing_order = dependency_order({
        position: {
            missing_positions[(target_id, dependency)]
            for dependency in runtime_graph.get((target_id, ref), [])
            if (target_id, dependency) in missing_positions
        }
        for position, (target_id, ref) in enumerate(missing_keys)
    })
    return dict(
        items=items, missing_dependencies=[missing[missing_keys[index]] for index in missing_order],
        import_roots=roots,
        execution_order=dependency_order(edges),
        required_refs={str(index): sorted(refs) for index, refs in required.items()},
    )


def dependency_order(edges):
    remaining = {key: set(value) for key, value in edges.items()}
    ordered = []
    while remaining:
        ready = sorted(key for key, deps in remaining.items() if not deps)
        if not ready:
            raise DependencyCheckError('The promotion batch has a dependency cycle.')
        ordered.extend(ready)
        for key in ready:
            del remaining[key]
        for deps in remaining.values():
            deps.difference_update(ready)
    return ordered


def enforce_dependencies(user, raw_item, allow_missing=False, accepted_repository_ids=(), check_targets=True):
    if type(allow_missing) is not bool:
        raise ValidationError('allow_missing_dependencies must be a boolean.')
    if not isinstance(accepted_repository_ids, (list, tuple)) or any(
        type(pk) is not int for pk in accepted_repository_ids
    ):
        raise ValidationError('accepted_repository_ids must contain numeric IDs.')
    items = resolve_items(user, [raw_item], check_targets=check_targets)
    plan = inspect_dependencies(user, items, probe_upstream=False)
    unresolved = [
        dep for dep in plan['missing_dependencies']
        if not any(not repo['related'] and repo['id'] in accepted_repository_ids
                   for repo in dep['repositories'])
    ]
    if unresolved and not allow_missing:
        error = DependencyCheckError(
            'Promotion dependencies require confirmation: ' +
            ', '.join(dep['ref'] for dep in unresolved)
        )
        error.plan = plan
        raise error
    return plan
