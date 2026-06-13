import uuid
from decimal import Decimal
from rest_framework import serializers
from .models import Account, Transaction


class AccountSerializer(serializers.ModelSerializer):
    class Meta:
        model = Account
        fields = ['id', 'name', 'currency', 'balance', 'is_active', 'created_at']
        read_only_fields = ['id', 'balance', 'created_at']


class CreateTransactionSerializer(serializers.Serializer):
    source_account_id = serializers.UUIDField()
    destination_account_id = serializers.UUIDField()
    amount = serializers.DecimalField(max_digits=19, decimal_places=4, min_value=Decimal('0.0001'))
    currency = serializers.ChoiceField(choices=['USD', 'EUR', 'GBP'])
    metadata = serializers.JSONField(required=False, default=dict)

    def validate(self, attrs):
        if attrs['source_account_id'] == attrs['destination_account_id']:
            raise serializers.ValidationError("Source and destination accounts must differ.")
        return attrs


class TransactionEntrySerializer(serializers.ModelSerializer):
    account_id = serializers.UUIDField(source='account_id')

    class Meta:
        model = Transaction
        fields = [
            'id', 'correlation_id', 'account_id', 'entry_type',
            'amount', 'currency', 'status', 'created_at',
        ]


class TransactionResponseSerializer(serializers.Serializer):
    correlation_id = serializers.UUIDField()
    status = serializers.CharField()
    entries = TransactionEntrySerializer(many=True)
    created_at = serializers.DateTimeField()
