from rest_framework import serializers
from rest_framework.validators import UniqueValidator
from django.db.models import Q
from apps.users.models import User, UserProfile, APIToken
from apps.flatpak.models import GPGKey, Repository, RepositorySubset, Package, Build, BuildArtifact, BuildLog, Token
from apps.flatpak.models import ExternalRef, ExternalRefVersion, ExternalRefPromotion, Promotion


class UserSerializer(serializers.ModelSerializer):
    class Meta:
        model = User
        fields = ['id', 'username', 'email', 'first_name', 'last_name',
                  'is_local', 'created_at']
        read_only_fields = ['id', 'created_at']


class UserProfileSerializer(serializers.ModelSerializer):
    user = UserSerializer(read_only=True)
    user_id = serializers.PrimaryKeyRelatedField(
        source='user',
        queryset=User.objects.all(),
        write_only=True,
        # user is a OneToOneField; validate here so a duplicate is a 400, not a 500.
        validators=[UniqueValidator(queryset=UserProfile.objects.all())],
    )
    
    class Meta:
        model = UserProfile
        fields = ['id', 'user', 'user_id', 'bio', 'phone', 'organization']
        read_only_fields = ['id']


class APITokenSerializer(serializers.ModelSerializer):
    class Meta:
        model = APIToken
        fields = ['id', 'name', 'token', 'created_at', 'last_used', 'expires_at', 'is_active']
        read_only_fields = ['id', 'token', 'created_at', 'last_used']


class GPGKeySerializer(serializers.ModelSerializer):
    created_by = UserSerializer(read_only=True)
    
    class Meta:
        model = GPGKey
        fields = ['id', 'name', 'email', 'key_id', 'fingerprint', 'public_key', 
                  'passphrase_hint', 'created_by', 'created_at', 'updated_at', 'is_active']
        read_only_fields = ['id', 'created_at', 'updated_at']
        # Never expose private_key through API


class GPGKeyListSerializer(serializers.ModelSerializer):
    """Lighter serializer for list views"""
    created_by_username = serializers.CharField(source='created_by.username', read_only=True)
    
    class Meta:
        model = GPGKey
        fields = ['id', 'name', 'email', 'key_id', 'fingerprint', 'is_active', 
                  'created_by_username', 'created_at']


class RepositorySubsetSerializer(serializers.ModelSerializer):
    repository_id = serializers.PrimaryKeyRelatedField(
        source='repository', queryset=Repository.objects.all(), write_only=True
    )
    
    class Meta:
        model = RepositorySubset
        fields = ['id', 'name', 'collection_id', 'base_url', 'repository_id']
        read_only_fields = ['id']


class RepositorySerializer(serializers.ModelSerializer):
    created_by = UserSerializer(read_only=True)
    gpg_key = GPGKeyListSerializer(read_only=True)
    gpg_key_id = serializers.IntegerField(write_only=True, required=False, allow_null=True)
    build_count = serializers.SerializerMethodField()
    subsets = RepositorySubsetSerializer(many=True, read_only=True)
    repo_path = serializers.CharField(read_only=True)
    public_key_path = serializers.SerializerMethodField()
    parent_repos = serializers.PrimaryKeyRelatedField(many=True, queryset=Repository.objects.all(), required=False)
    parent_repo_names = serializers.SerializerMethodField()
    child_repo_names = serializers.SerializerMethodField()
    
    class Meta:
        model = Repository
        fields = ['id', 'name', 'collection_id', 'description', 'gpg_key', 'gpg_key_id',
                  'parent_repos', 'parent_repo_names', 'child_repo_names',
                  'subsets', 'repo_path', 'public_key_path', 'created_by', 'created_at', 
                  'updated_at', 'is_active', 'build_count']
        read_only_fields = ['id', 'created_at', 'updated_at', 'repo_path']
    
    def get_build_count(self, obj):
        return Build.objects.filter(
            Q(package__repository=obj) | Q(bst_source__repository=obj)
        ).count()
    
    def get_public_key_path(self, obj):
        return obj.get_public_key_path()
    
    def get_parent_repo_names(self, obj):
        return [parent.name for parent in obj.parent_repos.all()]
    
    def get_child_repo_names(self, obj):
        return [child.name for child in obj.child_repos.all()]


class BuildArtifactSerializer(serializers.ModelSerializer):
    build_id = serializers.PrimaryKeyRelatedField(
        source='build', queryset=Build.objects.all(), write_only=True
    )
    
    class Meta:
        model = BuildArtifact
        fields = ['id', 'filename', 'file_path', 'file_size', 'checksum',
                  'uploaded_at', 'build_id']
        read_only_fields = ['id', 'uploaded_at']


class BuildLogSerializer(serializers.ModelSerializer):
    class Meta:
        model = BuildLog
        fields = ['id', 'message', 'level', 'timestamp']
        read_only_fields = ['id', 'timestamp']


class BuildSerializer(serializers.ModelSerializer):
    """Serializer for Build history records."""
    package_id = serializers.IntegerField(source='package.id', read_only=True)
    package_package_id = serializers.CharField(source='package.package_id', read_only=True)
    package_name = serializers.CharField(source='package.package_name', read_only=True)
    repository_name = serializers.CharField(source='package.repository.name', read_only=True)
    logs = BuildLogSerializer(many=True, read_only=True)
    artifacts = BuildArtifactSerializer(many=True, read_only=True)
    
    class Meta:
        model = Build
        fields = ['id', 'package_id', 'package_package_id', 'package_name', 'build_number',
                  'version', 'source_commit', 'commit_hash', 'dependencies', 
                  'status', 'error_message', 'repository_name',
                  'started_at', 'completed_at', 'artifacts', 'logs']
        read_only_fields = ['id', 'started_at', 'completed_at']


class PackageSerializer(serializers.ModelSerializer):
    """Serializer for Package (main configuration) records."""
    repository = RepositorySerializer(read_only=True)
    repository_id = serializers.IntegerField(write_only=True)
    created_by = UserSerializer(read_only=True)
    builds = BuildSerializer(many=True, read_only=True)
    latest_build = serializers.SerializerMethodField()
    
    class Meta:
        model = Package
        fields = ['id', 'package_id', 'package_name', 'version', 'git_repo_url', 'git_branch', 
                  'source_commit', 'branch', 'arch', 'status', 'commit_hash', 'dependencies',
                  'repository', 'repository_id', 'created_by', 'created_at', 'build_number',
                  'error_message', 'builds', 'latest_build']
        read_only_fields = ['id', 'source_commit', 'commit_hash', 'created_at', 'build_number']
    
    def get_latest_build(self, obj):
        """Get the most recent Build history record."""
        latest = obj.builds.order_by('-build_number').first()
        if latest:
            return BuildSerializer(latest).data
        return None


class TokenSerializer(serializers.ModelSerializer):
    repository = RepositorySerializer(read_only=True)
    repository_id = serializers.IntegerField(write_only=True)
    
    class Meta:
        model = Token
        fields = ['id', 'name', 'token', 'token_type', 'repository', 'repository_id',
                  'created_at', 'expires_at', 'is_active']
        read_only_fields = ['id', 'token', 'created_at']


class PromotionRequestSerializer(serializers.Serializer):
    target_repo_id = serializers.IntegerField(min_value=1)
    external_ref_version_id = serializers.IntegerField(min_value=1, required=False)
    allow_missing_dependencies = serializers.BooleanField(default=False)
    accepted_repository_ids = serializers.ListField(
        child=serializers.IntegerField(min_value=1), default=list,
    )


class ExternalRefVersionSerializer(serializers.ModelSerializer):
    class Meta:
        model = ExternalRefVersion
        fields = ['id', 'ref', 'commit_hash', 'status', 'pulled_at',
                  'source_published_at', 'error_message']
        read_only_fields = fields


class ExternalRefSerializer(serializers.ModelSerializer):
    versions = ExternalRefVersionSerializer(many=True, read_only=True)

    class Meta:
        model = ExternalRef
        fields = ['id', 'repository', 'remote', 'ref', 'display_name', 'commit_hash',
                  'status', 'error_message', 'log', 'last_pulled_at', 'versions']
        read_only_fields = ['id', 'commit_hash', 'status', 'error_message', 'log', 'last_pulled_at', 'versions']
        validators = []

    def validate(self, attrs):
        request = self.context['request']
        from apps.users.mixins import scope_queryset_for_user
        repository = attrs.get('repository')
        if repository and not scope_queryset_for_user(
            Repository.objects.filter(pk=repository.pk), request.user, 'repositories'
        ).exists():
            raise serializers.ValidationError({'repository': 'Repository is outside your organisation scope.'})
        if repository and (not repository.is_active or repository.parent_repos.exists()):
            raise serializers.ValidationError({'repository': 'Choose an active top-level repository.'})
        remote = attrs.get('remote')
        if remote and not remote.is_active:
            raise serializers.ValidationError({'remote': 'Remote is disabled.'})
        return attrs


class PromotionSerializer(serializers.ModelSerializer):
    class Meta:
        model = Promotion
        fields = ['id', 'build', 'package', 'target_repo', 'status', 'error_message',
                  'promoted_by', 'created_at', 'completed_at']
        read_only_fields = fields


class ExternalRefPromotionSerializer(serializers.ModelSerializer):
    class Meta:
        model = ExternalRefPromotion
        fields = ['id', 'external_ref', 'external_ref_version', 'target_repo', 'status',
                  'error_message', 'promoted_by', 'created_at', 'completed_at']
        read_only_fields = fields
