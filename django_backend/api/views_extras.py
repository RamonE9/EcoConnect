from rest_framework import status
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from django.shortcuts import get_object_or_404
from django.db import transaction
from django.db.models import Sum
from django.utils import timezone
from .models import User, Redemption, Expense, TransferRequest, Incentive
from .serializers import RedemptionSerializer, ExpenseSerializer, TransferRequestSerializer, IncentiveSerializer

@api_view(['GET', 'POST'])
@permission_classes([IsAuthenticated])
def handle_redemptions(request):
    user = request.user
    if request.method == 'GET':
        if user.role == 'admin':
            redemptions = Redemption.objects.filter(user__barangay=user.barangay).order_by('-timestamp')
        else:
            redemptions = Redemption.objects.filter(user=user).order_by('-timestamp')
        return Response(RedemptionSerializer(redemptions, many=True).data, status=status.HTTP_200_OK)

    elif request.method == 'POST':
        data = request.data
        item_name = data.get('item_name')
        points_spent = data.get('points_spent')
        incentive_id = data.get('incentive_id')  # optional — for stock-tracked items

        # Points are deducted immediately at redemption time (not when the admin
        # releases the item). The user row and the incentive row are locked inside
        # a transaction so double-clicks / parallel requests cannot spend the same
        # points twice or oversell stock.
        with transaction.atomic():
            locked_user = User.objects.select_for_update().get(pk=user.pk)

            if incentive_id:
                incentive = Incentive.objects.select_for_update().filter(
                    id=incentive_id, barangay=locked_user.barangay, is_active=True
                ).first()
                if not incentive:
                    return Response({"message": "Reward not found"}, status=status.HTTP_404_NOT_FOUND)
                if incentive.stock <= 0:
                    return Response({"message": "This item is out of stock"}, status=status.HTTP_400_BAD_REQUEST)
                # Always trust the server-side price, never the client's
                item_name = incentive.name
                cost = incentive.points_cost
            else:
                if not item_name or points_spent is None:
                    return Response({"message": "Missing item name or points"}, status=status.HTTP_400_BAD_REQUEST)
                try:
                    cost = int(points_spent)
                except (TypeError, ValueError):
                    return Response({"message": "Invalid points value"}, status=status.HTTP_400_BAD_REQUEST)
                if cost <= 0:
                    return Response({"message": "Invalid points value"}, status=status.HTTP_400_BAD_REQUEST)
                incentive = None

            if locked_user.points < cost:
                return Response({"message": "Insufficient points"}, status=status.HTTP_400_BAD_REQUEST)

            if incentive:
                incentive.stock -= 1
                incentive.save(update_fields=['stock'])

            locked_user.points -= cost
            locked_user.save(update_fields=['points'])

            redemption = Redemption.objects.create(
                user=locked_user,
                item_name=item_name,
                points_spent=cost
            )

        payload = RedemptionSerializer(redemption).data
        payload['remaining_points'] = locked_user.points
        return Response(payload, status=status.HTTP_201_CREATED)

@api_view(['POST'])
@permission_classes([IsAuthenticated])
def approve_redemption(request, redemption_id):
    user = request.user
    if user.role not in ['admin', 'official']:
        return Response({"message": "Unauthorized"}, status=status.HTTP_403_FORBIDDEN)
    
    redemption = get_object_or_404(Redemption, id=redemption_id)
    if redemption.user.barangay != user.barangay:
        return Response({"message": "Unauthorized: Different barangay"}, status=status.HTTP_403_FORBIDDEN)

    redemption.status = 'Claimed'
    redemption.save()
    return Response(RedemptionSerializer(redemption).data, status=status.HTTP_200_OK)

@api_view(['GET', 'POST'])
@permission_classes([IsAuthenticated])
def handle_expenses(request):
    user = request.user
    if user.role not in ['admin', 'official', 'barangay_official']:
        return Response({"message": "Unauthorized"}, status=status.HTTP_403_FORBIDDEN)

    if request.method == 'GET':
        expenses = Expense.objects.filter(barangay=user.barangay).order_by('-date')
        return Response(ExpenseSerializer(expenses, many=True).data, status=status.HTTP_200_OK)

    elif request.method == 'POST':
        data = request.data
        expense_date = data.get('date') or timezone.now().strftime('%Y-%m-%d')
        
        expense = Expense.objects.create(
            barangay=user.barangay,
            amount=float(data.get('amount', 0)),
            description=data.get('description', 'No Description'),
            category=data.get('category', 'Spent'),
            date=expense_date
        )
        return Response(ExpenseSerializer(expense).data, status=status.HTTP_201_CREATED)

@api_view(['GET'])
@permission_classes([IsAuthenticated])
def get_expense_summary(request):
    user = request.user
    if user.role not in ['admin', 'official', 'barangay_official']:
        return Response({"message": "Unauthorized"}, status=status.HTTP_403_FORBIDDEN)

    total_budget = Expense.objects.filter(barangay=user.barangay, category='Budget').aggregate(Sum('amount'))['amount__sum'] or 0
    total_spent = Expense.objects.filter(barangay=user.barangay, category='Spent').aggregate(Sum('amount'))['amount__sum'] or 0
    
    return Response({
        "total_budget": total_budget,
        "total_spent": total_spent,
        "remaining": total_budget - total_spent
    }, status=status.HTTP_200_OK)

@api_view(['GET', 'POST'])
@permission_classes([IsAuthenticated])
def handle_transfer_requests(request):
    user = request.user
    if request.method == 'GET':
        requests = TransferRequest.objects.filter(user=user).order_by('-created_at')
        return Response(TransferRequestSerializer(requests, many=True).data, status=status.HTTP_200_OK)

    elif request.method == 'POST':
        data = request.data
        source = user.barangay
        target = data.get('target_barangay')
        reason = data.get('reason')

        if not target:
            return Response({"message": "Target barangay required"}, status=status.HTTP_400_BAD_REQUEST)

        transfer = TransferRequest.objects.create(
            user=user,
            source_barangay=source,
            target_barangay=target,
            reason=reason
        )
        return Response(TransferRequestSerializer(transfer).data, status=status.HTTP_201_CREATED)

@api_view(['GET'])
@permission_classes([IsAuthenticated])
def get_incoming_transfers(request):
    user = request.user
    if user.role != 'admin':
        return Response({"message": "Unauthorized"}, status=status.HTTP_403_FORBIDDEN)
        
    requests = TransferRequest.objects.filter(target_barangay=user.barangay).order_by('-created_at')
    return Response(TransferRequestSerializer(requests, many=True).data, status=status.HTTP_200_OK)

@api_view(['POST'])
@permission_classes([IsAuthenticated])
def handle_transfer_decision(request):
    user = request.user
    if user.role != 'admin':
        return Response({"message": "Unauthorized"}, status=status.HTTP_403_FORBIDDEN)

    data = request.data
    request_id = data.get('request_id')
    decision = data.get('decision') # Approved or Rejected

    transfer = get_object_or_404(TransferRequest, id=request_id)
    
    if transfer.target_barangay != user.barangay:
         return Response({"message": "Unauthorized: Not the target barangay admin"}, status=status.HTTP_403_FORBIDDEN)

    if decision not in ('Approved', 'Rejected'):
        return Response({"message": "Decision must be Approved or Rejected"}, status=status.HTTP_400_BAD_REQUEST)

    if transfer.status != 'Pending':
        return Response({"message": f"Request already {transfer.status.lower()}"}, status=status.HTTP_400_BAD_REQUEST)

    if decision == 'Approved':
        target_user = transfer.user
        target_user.barangay = transfer.target_barangay
        target_user.save()

    transfer.status = decision
    transfer.decided_at = timezone.now()
    transfer.decided_by = user
    transfer.save()
    return Response(TransferRequestSerializer(transfer).data, status=status.HTTP_200_OK)

@api_view(['POST'])
@permission_classes([IsAuthenticated])
def direct_transfer(request, user_id):
    admin = request.user
    if admin.role != 'admin':
        return Response({"message": "Unauthorized"}, status=status.HTTP_403_FORBIDDEN)
        
    target_user = get_object_or_404(User, id=user_id)
    new_barangay = request.data.get('new_barangay')
    
    if not new_barangay:
        return Response({"message": "New barangay required"}, status=status.HTTP_400_BAD_REQUEST)
        
    target_user.barangay = new_barangay
    target_user.save()
    
    return Response({"message": "User transferred successfully"}, status=status.HTTP_200_OK)

# ─── Incentive / Stock Management ──────────────────────────────────────────────

@api_view(['GET', 'POST'])
@permission_classes([IsAuthenticated])
def handle_incentives(request):
    """
    GET  — residents & admins: list active incentives for their barangay
    POST — admins/officials only: create a new incentive
    """
    user = request.user

    if request.method == 'GET':
        incentives = Incentive.objects.filter(barangay=user.barangay, is_active=True)
        return Response(IncentiveSerializer(incentives, many=True).data, status=status.HTTP_200_OK)

    elif request.method == 'POST':
        if user.role not in ['admin', 'official', 'barangay_official']:
            return Response({"message": "Unauthorized"}, status=status.HTTP_403_FORBIDDEN)

        data = request.data
        incentive = Incentive.objects.create(
            barangay=user.barangay,
            name=data.get('name', 'New Item'),
            points_cost=int(data.get('points_cost', 50)),
            stock=int(data.get('stock', 0)),
            icon=data.get('icon', '🎁'),
            is_active=True
        )
        return Response(IncentiveSerializer(incentive).data, status=status.HTTP_201_CREATED)

@api_view(['PUT', 'DELETE'])
@permission_classes([IsAuthenticated])
def incentive_detail(request, incentive_id):
    """
    PUT    — update stock, price, name, or active status
    DELETE — deactivate (soft-delete) an incentive
    """
    user = request.user
    if user.role not in ['admin', 'official', 'barangay_official']:
        return Response({"message": "Unauthorized"}, status=status.HTTP_403_FORBIDDEN)

    incentive = get_object_or_404(Incentive, id=incentive_id)
    if incentive.barangay != user.barangay:
        return Response({"message": "Unauthorized: Incentive belongs to a different barangay"}, status=status.HTTP_403_FORBIDDEN)

    if request.method == 'PUT':
        data = request.data
        incentive.name = data.get('name', incentive.name)
        incentive.points_cost = int(data.get('points_cost', incentive.points_cost))
        incentive.stock = int(data.get('stock', incentive.stock))
        incentive.icon = data.get('icon', incentive.icon)
        incentive.is_active = data.get('is_active', incentive.is_active)
        incentive.save()
        return Response(IncentiveSerializer(incentive).data, status=status.HTTP_200_OK)

    elif request.method == 'DELETE':
        incentive.is_active = False
        incentive.save()
        return Response({"message": "Incentive removed"}, status=status.HTTP_200_OK)
