from django.urls import path
from .views import (
    AccountDetailView,
    AccountListCreateView,
    AccountTransactionHistoryView,
    TransactionCreateView,
)

urlpatterns = [
    path('accounts/', AccountListCreateView.as_view(), name='account-list-create'),
    path('accounts/<uuid:pk>/', AccountDetailView.as_view(), name='account-detail'),
    path('accounts/<uuid:pk>/transactions/', AccountTransactionHistoryView.as_view(), name='account-transactions'),
    path('transactions/', TransactionCreateView.as_view(), name='transaction-create'),
]
