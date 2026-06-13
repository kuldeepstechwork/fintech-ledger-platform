import uuid

from rest_framework import status
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from .models import Account, Transaction
from .serializers import AccountSerializer, CreateTransactionSerializer, TransactionEntrySerializer
from .services import (
    AccountNotFoundError,
    CurrencyMismatchError,
    IdempotencyConflictError,
    InsufficientFundsError,
    create_payment,
)


class AccountListCreateView(APIView):
    def get(self, request: Request) -> Response:
        accounts = Account.objects.filter(is_active=True).order_by('created_at')
        return Response(AccountSerializer(accounts, many=True).data)

    def post(self, request: Request) -> Response:
        serializer = AccountSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        account = serializer.save()
        return Response(AccountSerializer(account).data, status=status.HTTP_201_CREATED)


class AccountDetailView(APIView):
    def get(self, request: Request, pk: uuid.UUID) -> Response:
        try:
            account = Account.objects.get(pk=pk, is_active=True)
        except Account.DoesNotExist:
            return Response({'detail': 'Not found.'}, status=status.HTTP_404_NOT_FOUND)
        return Response(AccountSerializer(account).data)


class AccountTransactionHistoryView(APIView):
    """
    GET /accounts/{pk}/transactions/

    Read-heavy history endpoint — routed to the replica via DATABASE_ROUTERS.
    Supports optional query params:
      ?status=SETTLED|PENDING|FAILED|REVERSED
      ?limit=100 (default 50, max 500)
      ?before=<ISO datetime>  — cursor for pagination

    This endpoint deliberately does NOT read the fresh balance from the primary.
    If the caller needs the current balance, they should fetch GET /accounts/{pk}/
    which hits the primary. This is the "which queries go where" rule documented
    in ADR-002.
    """

    def get(self, request: Request, pk: uuid.UUID) -> Response:
        try:
            # Account lookup goes to primary (non-history model)
            account = Account.objects.get(pk=pk, is_active=True)
        except Account.DoesNotExist:
            return Response({'detail': 'Not found.'}, status=status.HTTP_404_NOT_FOUND)

        qs = (
            Transaction.objects
            .filter(account=account)
            .order_by('-created_at')
            .select_related('idempotency_key')
        )

        status_filter = request.query_params.get('status')
        if status_filter:
            normalized = status_filter.upper()
            if normalized not in Transaction.Status.values:
                return Response(
                    {'detail': f"Invalid status '{status_filter}'. Valid values: {Transaction.Status.values}"},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            qs = qs.filter(status=normalized)

        before = request.query_params.get('before')
        if before:
            from django.utils.dateparse import parse_datetime
            dt = parse_datetime(before)
            if dt:
                qs = qs.filter(created_at__lt=dt)

        try:
            limit = min(int(request.query_params.get('limit', 50)), 500)
        except (ValueError, TypeError):
            limit = 50

        entry_list = list(qs[:limit])
        return Response({
            'account_id': str(account.id),
            'count': len(entry_list),
            'entries': TransactionEntrySerializer(entry_list, many=True).data,
        })


class TransactionCreateView(APIView):
    """
    POST /transactions/

    Required header: Idempotency-Key: <uuid>

    Idempotent — safe to retry on network failure. A second request with the
    same Idempotency-Key and identical body returns the original 201 response.
    A second request with the same key but a different body returns 422.
    """

    def post(self, request: Request) -> Response:
        raw_key = request.headers.get('Idempotency-Key')
        if not raw_key:
            return Response(
                {'detail': 'Idempotency-Key header is required.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            idempotency_key = uuid.UUID(raw_key)
        except ValueError:
            return Response(
                {'detail': 'Idempotency-Key must be a valid UUID.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        serializer = CreateTransactionSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        try:
            result = create_payment(
                idempotency_key=idempotency_key,
                source_account_id=data['source_account_id'],
                destination_account_id=data['destination_account_id'],
                amount=data['amount'],
                currency=data['currency'],
                metadata=data.get('metadata', {}),
                actor=str(request.user) if request.user.is_authenticated else 'api',
            )
        except IdempotencyConflictError as e:
            return Response({'detail': str(e)}, status=status.HTTP_422_UNPROCESSABLE_ENTITY)
        except AccountNotFoundError as e:
            return Response({'detail': str(e)}, status=status.HTTP_404_NOT_FOUND)
        except (InsufficientFundsError, CurrencyMismatchError) as e:
            return Response({'detail': str(e)}, status=status.HTTP_422_UNPROCESSABLE_ENTITY)

        was_cached = result.pop('cached', False)
        response_status = status.HTTP_200_OK if was_cached else status.HTTP_201_CREATED
        return Response(result, status=response_status)
