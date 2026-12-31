"""
API Serializers for the chat with the Authoring Assistant
"""
from rest_framework import serializers


class AuthoringAssistantMessageSerializer(serializers.Serializer):
    """ Serializer for one message of a conversation """
    # Without "system", because the instructions for the model are not up to the browser.
    role = serializers.ChoiceField(choices=['user', 'assistant'])
    content = serializers.CharField(max_length=20_000)


class AuthoringAssistantChatSerializer(serializers.Serializer):
    """ Serializer for a question to the Authoring Assistant, together with the conversation before it """
    conversation_id = serializers.UUIDField()
    messages = AuthoringAssistantMessageSerializer(many=True, allow_empty=False)

    def validate_messages(self, messages):
        """ The last message is the question. """
        if messages[-1]['role'] != 'user':
            raise serializers.ValidationError('The last message must be from the user.')
        return messages
