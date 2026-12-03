from rest_framework import serializers
from rest_framework.decorators import api_view
from rest_framework.response import Response

from .models import WorkspaceSender
from .workspaces import workspace_for


class SenderFields(serializers.Serializer):
    from_name = serializers.CharField(max_length=255, allow_blank=True)
    signature = serializers.CharField(max_length=2000, allow_blank=True)

    def validate_from_name(self, value):
        if '\r' in value or '\n' in value:
            raise serializers.ValidationError('Use a single line for the sender name.')
        return value


@api_view(['GET', 'PUT'])
def workspace_sender(request):
    workspace = workspace_for(request)
    if request.method == 'PUT':
        fields = SenderFields(data=request.data)
        fields.is_valid(raise_exception=True)
        sender, _ = WorkspaceSender.objects.update_or_create(
            workspace=workspace, defaults=fields.validated_data,
        )
    else:
        sender = WorkspaceSender.objects.filter(workspace=workspace).first() or WorkspaceSender()
    return Response(SenderFields(sender).data)
