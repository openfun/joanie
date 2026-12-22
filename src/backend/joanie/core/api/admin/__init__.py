"""
Admin API Endpoints
"""

# pylint:disable=too-many-lines
import io
from decimal import Decimal, InvalidOperation
from http import HTTPStatus

from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Count
from django.http import FileResponse, JsonResponse, StreamingHttpResponse
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from django_filters.rest_framework import DjangoFilterBackend
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import (
    mixins,
    permissions,
    viewsets,
)
from rest_framework.decorators import action
from rest_framework.filters import OrderingFilter
from rest_framework.generics import get_object_or_404
from rest_framework.response import Response
from sentry_sdk import capture_exception

from joanie.core import enums, filters, models, serializers
from joanie.core.api.base import NestedGenericViewSet, SerializerPerActionMixin
from joanie.core.authentication import SessionAuthenticationWithAuthenticateHeader
from joanie.core.exceptions import CertificateGenerationError
from joanie.core.tasks import (
    generate_certificates_task,
    generate_orders_and_send_vouchers_task,
    update_organization_signatories_contracts_task,
)
from joanie.core.utils import contract_definition, issuers
from joanie.core.utils.batch_order import (
    get_active_offering_rule,
    send_mail_invitation_link,
    validate_success_payment,
)
from joanie.core.utils.offering import (
    get_generated_certificates,
    get_orders,
)
from joanie.core.utils.payment_schedule import get_transaction_references_to_refund
from joanie.payment import get_payment_backend

from .enrollment import EnrollmentViewSet  # pylint: disable=unused-import


class AliasOrderingFilter(OrderingFilter):
    """
    Custom filter to handle aliases in ordering fields.
    """

    def remove_invalid_fields(self, queryset, fields, view, request):
        """
        Remove invalid fields from the ordering list.
        """
        if not hasattr(view, "ordering_aliases"):
            return super().remove_invalid_fields(queryset, fields, view, request)

        valid_fields = []
        for term in fields:
            # Strip a potential '-' from the beginning.
            prefix = "-" if term.startswith("-") else ""
            field = term.lstrip("-")
            # Replace the alias if needed.
            if field in view.ordering_aliases:
                field = view.ordering_aliases[field]
            valid_fields.append(prefix + field)

        return valid_fields


# pylint: disable=too-many-ancestors
class OrganizationViewSet(viewsets.ModelViewSet):
    """
    Admin Organization ViewSet
    """

    authentication_classes = [SessionAuthenticationWithAuthenticateHeader]
    permission_classes = [permissions.IsAdminUser & permissions.DjangoModelPermissions]
    serializer_class = serializers.AdminOrganizationSerializer
    queryset = models.Organization.objects.all()
    filter_backends = [DjangoFilterBackend, AliasOrderingFilter]
    filterset_class = filters.OrganizationAdminFilterSet

    def get_serializer_class(self):
        """
        Return the serializer class to use depending on the action.
        """
        if self.action == "list":
            return serializers.AdminOrganizationLightSerializer
        return self.serializer_class


class ProductViewSet(viewsets.ModelViewSet):
    """
    Admin Product ViewSet
    """

    authentication_classes = [SessionAuthenticationWithAuthenticateHeader]
    permission_classes = [permissions.IsAdminUser & permissions.DjangoModelPermissions]
    serializer_class = serializers.AdminProductSerializer
    serializer_action_classes = {"list": serializers.AdminProductLightSerializer}
    queryset = models.Product.objects.all()
    filterset_class = filters.ProductAdminFilterSet
    filter_backends = [DjangoFilterBackend, AliasOrderingFilter]

    def get_serializer_class(self):
        if self.action in self.serializer_action_classes:
            return self.serializer_action_classes[self.action]
        return self.serializer_class


class CourseViewSet(viewsets.ModelViewSet):
    """
    Admin Course ViewSet
    """

    authentication_classes = [SessionAuthenticationWithAuthenticateHeader]
    permission_classes = [permissions.IsAdminUser & permissions.DjangoModelPermissions]
    serializer_class = serializers.AdminCourseSerializer
    queryset = models.Course.objects.all().prefetch_related("organizations", "products")
    filterset_class = filters.CourseAdminFilterSet

    def get_serializer_class(self):
        """
        Return the serializer class to use depending on the action.
        """
        if self.action == "list":
            return serializers.AdminCourseLightSerializer
        return self.serializer_class


class CourseRunViewSet(viewsets.ModelViewSet):
    """
    Admin CourseRun ViewSet
    """

    authentication_classes = [SessionAuthenticationWithAuthenticateHeader]
    permission_classes = [permissions.IsAdminUser & permissions.DjangoModelPermissions]
    serializer_class = serializers.AdminCourseRunSerializer
    queryset = models.CourseRun.objects.all().select_related("course")
    filterset_class = filters.CourseRunAdminFilterSet
    filter_backends = [DjangoFilterBackend, AliasOrderingFilter]

    def get_queryset(self):
        """
        Return CourseRun linked to specified course if an id is given or
        all CourseRuns
        """
        queryset = super().get_queryset()
        course_id = self.kwargs.get("course_id")

        if course_id:
            queryset = queryset.filter(course=course_id)

        return queryset


class CertificateDefinitionViewSet(viewsets.ModelViewSet):
    """
    Admin Certificate ViewSet
    """

    authentication_classes = [SessionAuthenticationWithAuthenticateHeader]
    permission_classes = [permissions.IsAdminUser & permissions.DjangoModelPermissions]
    serializer_class = serializers.AdminCertificateDefinitionSerializer
    queryset = models.CertificateDefinition.objects.all()
    filterset_class = filters.CertificateDefinitionAdminFilterSet
    filter_backends = [DjangoFilterBackend, AliasOrderingFilter]


class UserViewSet(mixins.ListModelMixin, viewsets.GenericViewSet):
    """
    Admin User ViewSet
    """

    authentication_classes = [SessionAuthenticationWithAuthenticateHeader]
    permission_classes = [permissions.IsAdminUser & permissions.DjangoModelPermissions]
    serializer_class = serializers.AdminUserSerializer
    me_serializer_class = serializers.AdminUserCompleteSerializer
    queryset = models.User.objects.all()
    filterset_class = filters.UserAdminFilterSet
    filter_backends = [DjangoFilterBackend, AliasOrderingFilter]
    ordering = ["username"]

    def get_queryset(self):
        """
        Only return users if a query is provided to filter them.
        """
        if not self.request.query_params.get(
            "query", None
        ) and not self.request.query_params.get("ids", None):
            return models.User.objects.none()

        return super().get_queryset()

    @action(
        detail=False,
        methods=["get"],
        url_name="me",
        url_path="me",
        permission_classes=[
            permissions.IsAdminUser & permissions.DjangoModelPermissions
        ],
    )
    def get_me(self, request):
        """
        Return information on currently logged user
        """
        context = {"request": request}
        return Response(self.me_serializer_class(request.user, context=context).data)


class CourseAccessViewSet(
    mixins.CreateModelMixin,
    mixins.UpdateModelMixin,
    mixins.DestroyModelMixin,
    NestedGenericViewSet,
):
    """
    Write only Course Access ViewSet
    """

    lookup_fields = ["course__pk", "pk"]
    lookup_url_kwargs = ["course_id", "pk"]
    authentication_classes = [SessionAuthenticationWithAuthenticateHeader]
    permission_classes = [permissions.IsAdminUser & permissions.DjangoModelPermissions]
    serializer_class = serializers.AdminCourseAccessSerializer
    queryset = models.CourseAccess.objects.all().select_related("user")
    filter_backends = [DjangoFilterBackend, AliasOrderingFilter]

    def get_serializer_context(self):
        """
        Extra context provided to the serializer class.
        """
        context = super().get_serializer_context()
        context["course_id"] = self.kwargs["course_id"]
        return context


class OrganizationAccessViewSet(
    mixins.CreateModelMixin,
    mixins.UpdateModelMixin,
    mixins.DestroyModelMixin,
    NestedGenericViewSet,
):
    """
    Write only Organization Access ViewSet
    """

    lookup_fields = ["organization_id", "pk"]
    lookup_url_kwargs = ["organization_id", "pk"]
    authentication_classes = [SessionAuthenticationWithAuthenticateHeader]
    permission_classes = [permissions.IsAdminUser & permissions.DjangoModelPermissions]
    serializer_class = serializers.AdminOrganizationAccessSerializer
    queryset = models.OrganizationAccess.objects.all().select_related("user")
    filter_backends = [DjangoFilterBackend, AliasOrderingFilter]

    def get_serializer_context(self):
        """
        Extra context provided to the serializer class.
        """
        context = super().get_serializer_context()
        context["organization_id"] = self.kwargs["organization_id"]
        return context

    def perform_create(self, serializer):
        """
        Creates organization access and updates the organization signatories
        for ongoing signature procedures when the role is 'owner'.
        """
        instance = serializer.save()

        if instance.role == enums.OWNER:
            update_organization_signatories_contracts_task.delay(
                organization_id=instance.organization_id
            )

    def perform_update(self, serializer):
        """
        Updates the organization access and may trigger adjustments to the organization's
        signatories for ongoing signature procedures.
        Such adjustments occur when there is a change in the instance user's role, specifically
        when transitioning to or from the 'owner' role.
        """
        instance_role_before_update = serializer.instance.role
        serializer.save()

        if any(
            role == enums.OWNER
            for role in (instance_role_before_update, serializer.instance.role)
        ):
            try:
                # ruff : noqa : BLE001
                # pylint: disable=broad-exception-caught
                update_organization_signatories_contracts_task.delay(
                    organization_id=serializer.instance.organization_id
                )
            except Exception as error:
                capture_exception(error)

    def perform_destroy(self, instance):
        """
        Deletes organization access and update the signatories of the organization
        when the deleted instance had the role 'owner'.
        """
        instance.delete()

        if instance.role == enums.OWNER:
            try:
                # ruff : noqa : BLE001
                # pylint: disable=broad-exception-caught
                update_organization_signatories_contracts_task.delay(
                    organization_id=instance.organization_id
                )
            except Exception as error:
                capture_exception(error)


class TargetCoursesViewSet(
    mixins.CreateModelMixin,
    mixins.UpdateModelMixin,
    mixins.DestroyModelMixin,
    NestedGenericViewSet,
):
    """
    Write only Product's TargetCourse ViewSet
    """

    lookup_fields = ["product__pk", "pk"]
    lookup_url_kwargs = ["product_id", "pk"]
    authentication_classes = [SessionAuthenticationWithAuthenticateHeader]
    permission_classes = [permissions.IsAdminUser & permissions.DjangoModelPermissions]
    serializer_class = serializers.AdminProductTargetCourseRelationSerializer
    queryset = models.ProductTargetCourseRelation.objects.all()

    def create(self, request, *args, **kwargs):
        """
        Parse and create the ProductTargetCourseRelation
        """
        data = request.data
        serializer = self.get_serializer(data=data)
        data["product"] = kwargs.get("product_id")
        # Data has to be fixed before validation because the front-end
        # may set "course_runs": "" which is not accepted by the serializer
        if not data.get("course_runs", None):
            data["course_runs"] = []
        if not serializer.is_valid():
            return Response(serializer.errors, status=HTTPStatus.BAD_REQUEST)
        course_runs = serializer.validated_data.pop("course_runs", [])
        relation = models.ProductTargetCourseRelation(**serializer.validated_data)
        relation.save()
        for course_run in course_runs:
            relation.course_runs.add(course_run)
        response = self.get_serializer(relation)
        return Response(response.data, status=HTTPStatus.CREATED)

    def partial_update(self, request, *args, **kwargs):
        """
        Parse and patch the ProductTargetCourseRelation
        """
        data = request.data
        data["product"] = kwargs.get("product_id")
        # Data has to be fixed before validation because the front-end
        # may set "course_runs": "" which is not accepted by the serializer
        if data.get("course_runs", None) == "":
            data["course_runs"] = []
        relation = self.queryset.get(product=data["product"], course=kwargs["pk"])
        serializer = self.get_serializer(relation, data=data, partial=True)
        if not serializer.is_valid():
            return Response(serializer.errors, status=HTTPStatus.BAD_REQUEST)
        course_runs = serializer.validated_data.pop("course_runs", None)
        models.ProductTargetCourseRelation.objects.filter(pk=relation.id).update(
            **serializer.validated_data
        )
        relation.refresh_from_db()
        if course_runs is not None:
            relation.course_runs.clear()
            for course_run in course_runs:
                relation.course_runs.add(course_run)
        response = self.get_serializer(relation)
        return Response(response.data, status=HTTPStatus.CREATED)

    def destroy(self, request, *args, **kwargs):
        """
        Delete the relation between product_id and course_id
        """
        product_id = kwargs.get("product_id")
        course_id = kwargs["pk"]
        self.queryset.get(product=product_id, course=course_id).delete()
        return Response(status=HTTPStatus.NO_CONTENT)

    @action(detail=False, methods=["POST"])
    def reorder(self, request, *args, **kwargs):  # pylint: disable=no-self-use, unused-argument
        """
        Allow to reorder target_courses for a product
        """
        product_id = kwargs.get("product_id")
        target_course_ids = request.data.pop("target_courses")
        all_target_courses = models.ProductTargetCourseRelation.objects.filter(
            product=product_id, course__in=target_course_ids
        )
        if len(all_target_courses) != len(target_course_ids):
            return Response(
                {
                    "target_courses": (
                        f"target_courses do not match those on product id {product_id}"
                    )
                },
                status=HTTPStatus.BAD_REQUEST,
            )
        for index, target_course_id in enumerate(target_course_ids):
            models.ProductTargetCourseRelation.objects.filter(
                product=product_id, course=target_course_id
            ).update(position=index)
        return Response(status=HTTPStatus.CREATED)


class TeacherViewSet(viewsets.ModelViewSet):
    """
    Admin Teacher ViewSet
    """

    authentication_classes = [SessionAuthenticationWithAuthenticateHeader]
    permission_classes = [permissions.IsAdminUser & permissions.DjangoModelPermissions]
    serializer_class = serializers.AdminTeacherSerializer
    queryset = models.Teacher.objects.all()
    filterset_class = filters.TeacherAdminFilterSet
    filter_backends = [DjangoFilterBackend, AliasOrderingFilter]


class SkillViewSet(viewsets.ModelViewSet):
    """
    Admin Skill ViewSet
    """

    authentication_classes = [SessionAuthenticationWithAuthenticateHeader]
    permission_classes = [permissions.IsAdminUser & permissions.DjangoModelPermissions]
    serializer_class = serializers.AdminSkillSerializer
    queryset = models.Skill.objects.all()
    filterset_class = filters.SkillAdminFilterSet
    filter_backends = [DjangoFilterBackend, AliasOrderingFilter]
    ordering_fields = ["translations__title"]


class ContractDefinitionViewSet(viewsets.ModelViewSet):
    """
    Admin Contract Definition ViewSet
    """

    authentication_classes = [SessionAuthenticationWithAuthenticateHeader]
    permission_classes = [permissions.IsAdminUser & permissions.DjangoModelPermissions]
    serializer_class = serializers.AdminContractDefinitionSerializer
    queryset = models.ContractDefinition.objects.all()
    filterset_class = filters.ContractDefinitionAdminFilterSet
    filter_backends = [DjangoFilterBackend, AliasOrderingFilter]


class QuoteDefinitionViewSet(viewsets.ModelViewSet):
    """
    Admin Quote Definition ViewSet
    """

    authentication_classes = [SessionAuthenticationWithAuthenticateHeader]
    permission_classes = [permissions.IsAdminUser & permissions.DjangoModelPermissions]
    serializer_class = serializers.AdminQuoteDefinitionSerializer
    queryset = models.QuoteDefinition.objects.all()
    filterset_class = filters.QuoteDefinitionAdminFilterSet
    filter_backends = [DjangoFilterBackend, AliasOrderingFilter]
    ordering = "created_on"


class OfferingViewSet(viewsets.ModelViewSet):
    """
    CourseProductRelation ViewSet
    """

    authentication_classes = [SessionAuthenticationWithAuthenticateHeader]
    permission_classes = [permissions.IsAdminUser & permissions.DjangoModelPermissions]
    serializer_class = serializers.AdminOfferingSerializer
    queryset = models.CourseProductRelation.objects.all().select_related(
        "course", "product"
    )
    filterset_class = filters.OfferingAdminFilterSet
    filter_backends = [DjangoFilterBackend, AliasOrderingFilter]
    ordering = ["-created_on"]

    @staticmethod
    def get_request_schema_parameters(create=False):
        """
        Return the parameters to use in the OpenAPI schema.
        """
        return [
            OpenApiParameter(
                name="course_id",
                required=create,
                type=OpenApiTypes.UUID,
            ),
            OpenApiParameter(
                name="product_id",
                required=create,
                type=OpenApiTypes.UUID,
            ),
            OpenApiParameter(
                name="organization_ids",
                required=False,
                type=OpenApiTypes.UUID,
                many=True,
            ),
        ]

    @extend_schema(parameters=get_request_schema_parameters(create=True))
    def create(self, request, *args, **kwargs):
        return super().create(request, *args, **kwargs)

    @extend_schema(parameters=get_request_schema_parameters())
    def update(self, request, *args, **kwargs):
        return super().update(request, *args, **kwargs)

    @extend_schema(parameters=get_request_schema_parameters())
    def partial_update(self, request, *args, **kwargs):
        return super().partial_update(request, *args, **kwargs)

    def destroy(self, request, *args, **kwargs):
        """
        Delete the offering between course_id and product_id
        """
        try:
            return super().destroy(request, *args, **kwargs)
        except ValidationError as error:
            return Response(
                {"detail": str(error)},
                status=HTTPStatus.FORBIDDEN,
            )

    @extend_schema(
        request=None,
        responses={
            (200, "application/json"): OpenApiTypes.OBJECT,
            404: serializers.ErrorResponseSerializer,
        },
    )
    @action(methods=["GET"], detail=True)
    def check_certificates_generation_process(self, request, pk=None):  # pylint:disable=unused-argument
        """
        Checks whether the Celery task for generating certificates is in progress or completed.
        If cached data is found, it indicates that the generation process is ongoing. Otherwise,
        it signifies that the task has been completed or has not been requested.
        """
        offering = self.get_object()

        if cache_data := cache.get(f"celery_certificate_generation_{offering.id}"):
            return JsonResponse(cache_data, status=HTTPStatus.OK)

        return JsonResponse(
            {"details": "No cache data found."}, status=HTTPStatus.NOT_FOUND
        )

    @extend_schema(
        request=None,
        responses={
            (201, "application/json"): OpenApiTypes.OBJECT,
            (202, "application/json"): OpenApiTypes.OBJECT,
            400: serializers.ErrorResponseSerializer,
        },
    )
    @action(methods=["POST"], detail=True)
    def generate_certificates(self, request, pk=None):  # pylint:disable=unused-argument
        """
        Generate the certificates for an offering when it is eligible.
        """
        offering = self.get_object()
        cache_key = f"celery_certificate_generation_{offering.id}"

        if cache_data := cache.get(cache_key):
            return JsonResponse(cache_data, status=HTTPStatus.ACCEPTED)

        # Prepare cache data before trigger celery's task.
        orders_ids = get_orders(offering)
        certificates_published = get_generated_certificates(offering)
        cache_data = {
            "offering_id": str(offering.id),
            "count_certificate_to_generate": len(orders_ids),
            "count_exist_before_generation": certificates_published.count(),
        }
        cache.set(cache_key, cache_data)

        try:
            # ruff : noqa: BLE001
            # pylint: disable=broad-exception-caught
            generate_certificates_task.delay(order_ids=orders_ids, cache_key=cache_key)
        except Exception as error:
            cache.delete(cache_key)
            capture_exception(error)
            return JsonResponse({"details": str(error)}, status=HTTPStatus.BAD_REQUEST)

        return JsonResponse(cache_data, status=HTTPStatus.CREATED)

    @extend_schema(
        request={"is_active": OpenApiTypes.BOOL},
        responses={
            200: OpenApiTypes.NONE,
            400: serializers.ErrorResponseSerializer,
        },
    )
    @action(methods=["PATCH"], detail=True, url_path="activate-deep-links")
    def activate_deep_links(self, request, pk=None):  # pylint: disable=unused-argument
        """
        Activate or deactivate all deep links related to the offering.
        """
        offering = self.get_object()

        if not "is_active" in request.data:
            return Response(
                _("is_active boolean value is required"),
                status=HTTPStatus.BAD_REQUEST,
            )

        is_active = request.data.get("is_active")

        if not isinstance(is_active, bool):
            return Response(
                _("is_active must be a boolean value."),
                status=HTTPStatus.BAD_REQUEST,
            )

        offering.activate_deep_links(is_active)

        return Response(status=HTTPStatus.OK)


class NestedOfferingRuleViewSet(
    SerializerPerActionMixin,
    viewsets.ModelViewSet,
    NestedGenericViewSet,
):
    """
    OfferingRule ViewSet
    """

    authentication_classes = [SessionAuthenticationWithAuthenticateHeader]
    permission_classes = [permissions.IsAdminUser & permissions.DjangoModelPermissions]
    serializer_classes = {
        "create": serializers.AdminOfferingRuleCreateSerializer,
        "update": serializers.AdminOfferingRuleUpdateSerializer,
        "partial_update": serializers.AdminOfferingRuleUpdateSerializer,
    }
    default_serializer_class = serializers.AdminOfferingRuleSerializer
    queryset = models.OfferingRule.objects.all().select_related(
        "course_product_relation", "discount"
    )
    ordering = "created_on"
    lookup_fields = ["course_product_relation", "pk"]
    lookup_url_kwargs = ["offering_id", "pk"]

    def create(self, request, *args, **kwargs):
        """
        Create a new OfferingRule using the offering_id from the URL
        """
        data = request.data
        data["offering"] = kwargs.get("offering_id")
        serializer = self.get_serializer(data=data)
        serializer.is_valid(raise_exception=True)
        self.perform_create(serializer)
        headers = self.get_success_headers(serializer.data)
        return Response(serializer.data, status=HTTPStatus.CREATED, headers=headers)


class NestedOfferingDeepLinkViewSet(viewsets.ModelViewSet, NestedGenericViewSet):
    """Admin Offering Deep Link ViewSet"""

    authentication_classes = [SessionAuthenticationWithAuthenticateHeader]
    permission_classes = [permissions.IsAdminUser & permissions.DjangoModelPermissions]
    serializer_class = serializers.AdminOfferingDeepLinkSerializer
    queryset = models.OfferingDeepLink.objects.all().select_related(
        "offering", "organization"
    )
    lookup_fields = ["offering", "pk"]
    lookup_url_kwargs = ["offering_id", "pk"]
    filter_backends = [DjangoFilterBackend, AliasOrderingFilter]

    def create(self, request, *args, **kwargs):
        """
        Create a `OfferingDeepLink` using the `offering_id` from the URL.
        """
        data = request.data.copy()
        offering_id = kwargs.get("offering_id")
        organization_id = data.pop("organization_id", None)
        data["offering"] = str(offering_id)
        data["organization"] = str(organization_id)

        offering = get_object_or_404(models.CourseProductRelation, pk=offering_id)
        if offering.product.type != enums.PRODUCT_TYPE_CREDENTIAL:
            return Response(
                _("Only product type credentials are allowed to have deep link."),
                status=HTTPStatus.BAD_REQUEST,
            )

        serializer = self.get_serializer(data=data)

        if not serializer.is_valid():
            return Response(serializer.errors, status=HTTPStatus.BAD_REQUEST)

        self.perform_create(serializer)
        headers = self.get_success_headers(serializer.data)
        return Response(serializer.data, status=HTTPStatus.CREATED, headers=headers)

    def update(self, request, *args, **kwargs):
        """Override update method to add the offering id from the url"""
        instance = self.get_object()

        partial = kwargs.pop("partial", False)
        offering_id = kwargs.pop("offering_id")
        data = request.data.copy()
        data["offering"] = str(offering_id)
        serializer = self.get_serializer(instance, data=data, partial=partial)

        if not serializer.is_valid():
            return Response(serializer.errors, status=HTTPStatus.BAD_REQUEST)

        self.perform_update(serializer)

        return Response(serializer.data)


class OrderViewSet(
    SerializerPerActionMixin,
    mixins.CreateModelMixin,
    mixins.DestroyModelMixin,
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
    viewsets.GenericViewSet,
):
    """
    Admin Order ViewSet
    """

    authentication_classes = [SessionAuthenticationWithAuthenticateHeader]
    permission_classes = [permissions.IsAdminUser & permissions.DjangoModelPermissions]
    serializer_classes = {
        "list": serializers.AdminOrderLightSerializer,
        "export": serializers.AdminOrderExportSerializer,
        "create": serializers.AdminOrderCreateSerializer,
    }
    serializer_class = serializers.AdminOrderSerializer
    default_serializer_class = serializers.AdminOrderSerializer
    filterset_class = filters.OrderAdminFilterSet
    queryset = models.Order.objects.all().select_related(
        "product",
        "owner",
        "course",
        "organization",
        "enrollment",
        "enrollment__course_run",
        "contract",
        "contract__definition",
        "certificate",
        "certificate__certificate_definition",
        "credit_card",
        "voucher",
    )

    # Map aliases to actual model field lookups.
    # For instance, the query parameter "product_title" will map to "product__translations__title"
    ordering_aliases = {
        "owner_name": "owner__first_name",
        "product_title": "product__translations__title",
        "organization_title": "organization__translations__title",
        "voucher": "voucher__code",
    }
    filter_backends = [DjangoFilterBackend, AliasOrderingFilter]

    def perform_create(self, serializer):
        """Create a standalone to_own order with a voucher."""
        discount_type = serializer.validated_data.pop("discount_type", None)
        discount_value = serializer.validated_data.pop("discount_value", None)

        nature = enums.ORDER_NATURE_B2C if discount_type else enums.ORDER_NATURE_CPF
        order = serializer.save(owner=None, nature=nature)

        if discount_type == "rate":
            discount, _ = models.Discount.objects.get_or_create(
                rate=float(discount_value / 100)
            )
        elif discount_type == "amount":
            discount, _ = models.Discount.objects.get_or_create(
                amount=int(discount_value)
            )
        else:
            discount, _ = models.Discount.objects.get_or_create(rate=1)

        order.voucher = models.Voucher.objects.create(
            discount=discount,
            multiple_use=False,
            multiple_users=False,
        )
        order.flow.assign()
        order.freeze_target_courses()
        order.state = enums.ORDER_STATE_TO_OWN
        order.save()

    @extend_schema(responses={201: serializers.AdminOrderSerializer})
    def create(self, request, *args, **kwargs):
        """Create a standalone to_own order and return the full read representation."""
        write_serializer = self.get_serializer(data=request.data)
        write_serializer.is_valid(raise_exception=True)
        self.perform_create(write_serializer)
        order = write_serializer.instance
        read_serializer = serializers.AdminOrderSerializer(
            order, context=self.get_serializer_context()
        )
        headers = self.get_success_headers(read_serializer.data)
        return Response(
            read_serializer.data, status=HTTPStatus.CREATED, headers=headers
        )

    def destroy(self, request, *args, **kwargs):
        """Cancels an order."""
        order = self.get_object()
        order.flow.cancel()
        return Response(status=HTTPStatus.NO_CONTENT)

    @extend_schema(
        request=None,
        responses={
            (200, "application/json"): serializers.AdminCertificateSerializer,
            (201, "application/json"): serializers.AdminCertificateSerializer,
            404: serializers.ErrorResponseSerializer,
            422: serializers.ErrorResponseSerializer,
        },
    )
    @action(methods=["POST"], detail=True)
    def generate_certificate(self, request, pk=None):  # pylint:disable=unused-argument
        """
        Generate the certificate for an order when it is eligible.
        """
        order = self.get_object()
        try:
            certificate, created = order.get_or_generate_certificate()
        except CertificateGenerationError as error:
            return JsonResponse(
                {"details": str(error)},
                status=HTTPStatus.UNPROCESSABLE_ENTITY,
            )

        certificate = serializers.AdminCertificateSerializer(certificate).data
        if not created:
            return Response(certificate, status=HTTPStatus.OK)

        return Response(certificate, status=HTTPStatus.CREATED)

    @action(methods=["POST"], detail=True)
    def refund(self, request, pk=None):  # pylint:disable=unused-argument
        """
        Refund an order only if the order is in state 'cancel' and at least 1 installment
        has been paid in the payment schedule.
        """
        order = self.get_object()

        order.flow.refunding()

        payment_backend = get_payment_backend()
        transaction_references_to_refund = get_transaction_references_to_refund(order)
        for reference, installment in transaction_references_to_refund.items():
            payment_backend.cancel_or_refund(
                amount=installment["amount"],
                reference=reference,
                installment_reference=installment["id"],
            )

        return Response(status=HTTPStatus.ACCEPTED)

    @extend_schema(
        request=None,
        responses={
            (200, "text/csv"): OpenApiTypes.OBJECT,
            404: serializers.ErrorResponseSerializer,
        },
    )
    @action(methods=["GET"], detail=False)
    def export(self, request):
        """
        Export orders to a CSV file.
        """
        queryset = self.filter_queryset(self.get_queryset())
        serializer = serializers.CSVExportListSerializer(
            queryset.iterator(), child=self.get_serializer()
        )
        now = timezone.now().strftime("%d-%m-%Y_%H-%M-%S")
        return StreamingHttpResponse(
            serializer.csv_stream(),
            content_type="text/csv",
            headers={"Content-Disposition": f'attachment; filename="orders_{now}.csv"'},
        )

    @extend_schema(
        request=None,
        responses={
            200: OpenApiTypes.NONE,
            422: serializers.ErrorResponseSerializer,
        },
    )
    @action(methods=["POST"], detail=True, url_path="confirm-withdrawal")
    def confirm_withdrawal(self, request, pk=None):  # pylint:disable=unused-argument
        """
        Confirm withdrawal an order if the state is in `pending_withdraw` exclusively and
        the product is type certificate.
        """
        order = self.get_object()

        if (
            order.product.type == enums.PRODUCT_TYPE_CREDENTIAL
            or order.state != enums.ORDER_STATE_PENDING_WITHDRAW
        ):
            return Response(
                {
                    "detail": _(
                        "Only orders with certificate products can be withdrawn "
                        "or in pending withdraw state"
                    )
                },
                status=HTTPStatus.UNPROCESSABLE_ENTITY,
            )

        order.confirm_withdrawal()

        return Response(status=HTTPStatus.OK)

    @extend_schema(
        request=None,
        responses={
            200: OpenApiTypes.NONE,
            422: serializers.ErrorResponseSerializer,
        },
    )
    @action(methods=["POST"], detail=True, url_path="reject-withdrawal")
    def reject_withdrawal(self, request, pk=None):  # pylint:disable=unused-argument
        """
        Reject withdrawal an order if the state is in `pending_withdraw` exclusively and
        the product is type certificate.
        """
        order = self.get_object()

        if (
            not order.product.type == enums.PRODUCT_TYPE_CERTIFICATE
            or order.state != enums.ORDER_STATE_PENDING_WITHDRAW
        ):
            return Response(
                {
                    "detail": _(
                        "Only orders with certificate products can be withdrawn "
                        "or in pending withdraw state"
                    )
                },
                status=HTTPStatus.UNPROCESSABLE_ENTITY,
            )

        order.reject_withdrawal()

        return Response(status=HTTPStatus.OK)


class BatchOrderViewSet(
    SerializerPerActionMixin,
    mixins.CreateModelMixin,
    mixins.RetrieveModelMixin,
    mixins.DestroyModelMixin,
    mixins.ListModelMixin,
    viewsets.GenericViewSet,
):
    """
    Admin Batch Order Viewset
    """

    authentication_classes = [SessionAuthenticationWithAuthenticateHeader]
    permission_classes = [permissions.IsAdminUser & permissions.DjangoModelPermissions]
    serializer_classes = {
        "list": serializers.AdminBatchOrderLightSerializer,
        "export": serializers.AdminBatchOrderExportSerializer,
    }
    default_serializer_class = serializers.AdminBatchOrderSerializer
    serializer_class = serializers.AdminBatchOrderSerializer
    queryset = models.BatchOrder.objects.all().select_related(
        "contract",
        "relation",
        "organization",
        "owner",
        "quote",
    )
    # Map aliases to model fields for ordering
    ordering_aliases = {
        "owner_name": "owner__first_name",
        "product_title": "relation__product__translations__title",
        "organization_title": "organization__translations__title",
        "course_code": "relation__course__code",
        "company_name": "company_name",
    }
    filter_backends = [DjangoFilterBackend, AliasOrderingFilter]
    filterset_class = filters.BatchOrderAdminFilterSet

    def perform_create(self, serializer):
        """Override `perform_create` to start the flow of the batch order object"""
        instance = serializer.save()
        instance.init_flow()

    @transaction.atomic
    def destroy(self, request, *args, **kwargs):
        """
        Cancel a batch order and abort the signing procedure at the provider if the
        agreement was submitted for signature and the buyer has not signed it yet
        """
        batch_order = self.get_object()

        batch_order.flow.cancel()

        if batch_order.has_orders_generated:
            # Delete orders and linked vouchers
            batch_order.cancel_orders()

        if (
            batch_order.has_contract
            and batch_order.contract_submitted
            and batch_order.contract.student_signed_on is None
        ):
            batch_order.abort_signing_procedure()

        return Response(status=HTTPStatus.NO_CONTENT)

    @action(methods=["POST"], detail=True, url_path="submit-for-signature")
    def submit_for_signature(self, request, pk=None):  # pylint:disable=unused-argument
        """
        Sends an email to the batch order owner with the invitation signature link to sign
        the contract.
        """
        batch_order = self.get_object()

        if not batch_order.is_signable:
            raise ValidationError(_("Batch order is not eligible to get signed."))

        if batch_order.offering_rules.exists():
            # Verify if the actual offering rule still accepts the number of seats requested
            if (
                batch_order.offering_rules.first().available_seats
                < batch_order.nb_seats
            ):
                initial_offering_rule = batch_order.offering_rules.first()
                batch_order.offering_rules.remove(initial_offering_rule)

                try:
                    offering_rule = get_active_offering_rule(
                        offering_id=batch_order.offering.id,
                        nb_seats=batch_order.nb_seats,
                    )
                except ValueError as exception:
                    raise ValidationError(
                        _(
                            "Cannot submit to signature, active offering rules have no seats left."
                        )
                    ) from exception

                batch_order.offering_rules.add(offering_rule)

        batch_order.submit_for_signature()

        send_mail_invitation_link(batch_order)

        return Response(status=HTTPStatus.ACCEPTED)

    @action(methods=["POST"], detail=True, url_path="generate-orders")
    def generate_orders(self, request, pk=None):  # pylint:disable=unused-argument
        """
        Generates the orders of the batch order when the state is completed exclusively.
        Once all orders are generated, the task will send the email with the voucher codes
        to the batch order's owner.
        """
        batch_order = self.get_object()

        if not batch_order.is_paid:
            raise ValidationError(
                _("Cannot generate orders, batch order is not in `completed` state")
            )

        if batch_order.has_orders_generated:
            raise ValidationError(
                _("Orders were already generated. Cannot generate twice.")
            )

        generate_orders_and_send_vouchers_task.delay(batch_order_id=str(batch_order.id))

        return Response(status=HTTPStatus.ACCEPTED)

    @action(
        methods=["PATCH"],
        detail=True,
        url_path="confirm-quote",
    )
    def confirm_quote(self, request, *args, **kwargs):
        """
        Confirm the organization has signed the quote and freeze total.
        """
        batch_order = self.get_object()

        if batch_order.is_canceled:
            raise ValidationError(
                _("Batch order is canceled, cannot confirm quote signature.")
            )

        if not batch_order.has_quote:
            raise ValidationError(_("You must generate the quote first."))

        if batch_order.quote.is_signed_by_organization or batch_order.total:
            raise ValidationError(_("Quote is already signed, and total is frozen."))

        total = request.data.get("total")
        if total is None or total == "":
            raise ValidationError(
                _("Missing total value. It's required to confirm quote.")
            )

        try:
            total = Decimal(str(total))
        except InvalidOperation:
            total = None

        if total is None or not total.is_finite() or total < 0:
            return Response(
                {"detail": _("Total must be a positive number or zero.")},
                status=HTTPStatus.BAD_REQUEST,
            )

        is_free = total == 0
        batch_order.freeze_total(total, is_free)

        return Response(status=HTTPStatus.OK)

    @extend_schema(
        responses={
            (200, "application/pdf"): OpenApiTypes.BINARY,
            400: serializers.ErrorResponseSerializer,
            404: serializers.ErrorResponseSerializer,
        },
    )
    @action(
        detail=True,
        methods=["GET"],
        url_path="download-quote",
    )
    def download_quote(self, request, *args, **kwargs):
        """
        When the batch order has a total, the related quote can be downloaded.
        """
        batch_order = self.get_object()
        quote = batch_order.quote

        if not quote.has_total:
            raise ValidationError("Quote does not have total, cannot download.")

        # Load the total into the context
        quote.context["batch_order"]["total"] = str(str(batch_order.total))

        context_with_images = contract_definition.embed_images_in_context(quote.context)
        quote_pdf_bytes = issuers.generate_document(
            name=quote.definition.name, context=context_with_images
        )
        quote_pdf_bytes_io = io.BytesIO(quote_pdf_bytes)
        quote_pdf_bytes_io.seek(0)

        return FileResponse(
            quote_pdf_bytes_io,
            as_attachment=True,
            filename=f"{quote.definition.title}-{quote.id}.pdf".replace(" ", "_"),
        )

    @action(
        methods=["PATCH"],
        detail=True,
        url_path="confirm-purchase-order",
    )
    def confirm_purchase_order(self, request, *args, **kwargs):
        """
        Confirm the purchase order when the batch order payment method is `purchase_order`.
        Once confirmed, the batch order's state transition to `to_sign`.
        """
        batch_order = self.get_object()
        purchase_order_reference = request.data.get(
            "purchase_order_reference", ""
        ).strip()

        if not batch_order.uses_purchase_order:
            raise ValidationError(
                _(
                    "Cannot confirm purchase order. Batch order payment"
                    f" method is {batch_order.payment_method}"
                )
            )

        if not (batch_order.quote.is_signed_by_organization and batch_order.total):
            raise ValidationError(
                _("Batch order's quote is not signed, nor has a total.")
            )

        if batch_order.quote.has_received_purchase_order:
            raise ValidationError(
                _("Batch order's quote purchase order already confirmed.")
            )

        if not purchase_order_reference:
            raise ValidationError(_("Purchase order reference is required."))

        batch_order.quote.tag_has_purchase_order(
            purchase_order_reference=purchase_order_reference
        )

        return Response(status=HTTPStatus.OK)

    @action(
        detail=True,
        methods=["POST"],
        url_path="confirm-bank-transfer",
    )
    def confirm_bank_transfer(self, request, *args, **kwargs):
        """
        Confirm the bank transfer of a batch order, it will validate the payment
        and generate the orders with their voucher codes.
        """
        batch_order = self.get_object()

        if not (
            batch_order.uses_bank_transfer
            and batch_order.is_eligible_to_validate_payment
        ):
            return Response(
                _("You are not allowed to validate the bank transfer."),
                status=HTTPStatus.BAD_REQUEST,
            )

        validate_success_payment(batch_order)
        batch_order.flow.update()

        return Response(status=HTTPStatus.OK)

    @extend_schema(
        request=None,
        responses={
            (200, "text/csv"): OpenApiTypes.OBJECT,
            404: serializers.ErrorResponseSerializer,
        },
    )
    @action(methods=["GET"], detail=False)
    def export(self, request):
        """
        Export batch orders to a CSV file.
        """
        queryset = self.filter_queryset(self.get_queryset())
        serializer = serializers.CSVExportListSerializer(
            queryset.iterator(), child=self.get_serializer()
        )
        now = timezone.now().strftime("%d-%m-%Y_%H-%M-%S")
        return StreamingHttpResponse(
            serializer.csv_stream(),
            content_type="text/csv",
            headers={
                "Content-Disposition": f'attachment; filename="batch_orders_{now}.csv"'
            },
        )


class OrganizationAddressViewSet(
    mixins.CreateModelMixin,
    mixins.UpdateModelMixin,
    mixins.DestroyModelMixin,
    NestedGenericViewSet,
):
    """
    Write only Address for Organizations ViewSet.
    """

    lookup_fields = ["organization__pk", "pk"]
    lookup_url_kwargs = ["organization_id", "pk"]
    authentication_classes = [SessionAuthenticationWithAuthenticateHeader]
    permission_classes = [permissions.IsAdminUser & permissions.DjangoModelPermissions]
    serializer_class = serializers.AdminOrganizationAddressSerializer
    queryset = models.Address.objects.filter(owner__isnull=True).select_related(
        "organization"
    )
    filter_backends = [DjangoFilterBackend, AliasOrderingFilter]

    def get_serializer_context(self):
        """
        Extra context provided to the serializer class.
        """
        context = super().get_serializer_context()
        context["organization_id"] = self.kwargs["organization_id"]
        return context

    def destroy(self, request, *args, **kwargs):
        """
        Delete the address of an organization when the relation exists only.
        """
        address = self.get_object()
        organization_id = self.kwargs["organization_id"]

        try:
            models.Address.objects.get(pk=address.pk, organization_id=organization_id)
        except models.Address.DoesNotExist as error:
            raise ValidationError(
                _(
                    "The relation does not exist between the address and the organization."
                )
            ) from error

        return super().destroy(request, *args, **kwargs)


class DiscountViewSet(viewsets.ModelViewSet):
    """Admin Discount Viewset"""

    authentication_classes = [SessionAuthenticationWithAuthenticateHeader]
    permission_classes = [permissions.IsAdminUser & permissions.DjangoModelPermissions]
    serializer_class = serializers.AdminDiscountSerializer
    queryset = models.Discount.objects.all()
    filterset_class = filters.DiscountAdminFilterSet


class VoucherViewSet(viewsets.ModelViewSet):
    """Admin Voucher Viewset"""

    authentication_classes = [SessionAuthenticationWithAuthenticateHeader]
    permission_classes = [permissions.IsAdminUser & permissions.DjangoModelPermissions]
    serializer_class = serializers.AdminVoucherSerializer
    queryset = models.Voucher.objects.all()
    filterset_class = filters.VoucherAdminFilterSet
    ordering = "-created_on"

    def list(self, request, *args, **kwargs):
        """
        List vouchers with optional filtering and ordering.
        """
        queryset = self.filter_queryset(self.get_queryset())
        if not "ordering" in request.query_params:
            queryset = queryset.order_by(self.ordering)
        else:
            ordering = request.query_params["ordering"]
            if "orders_count" in ordering:
                queryset = queryset.annotate(
                    orders_count=Count("orders", distinct=True)
                ).order_by(ordering)
            elif "discount" in ordering:
                if "-" in ordering:
                    queryset = queryset.order_by("-discount__amount", "-discount__rate")
                else:
                    queryset = queryset.order_by("discount__rate", "discount__amount")
            else:
                queryset = queryset.order_by(ordering)

        page = self.paginate_queryset(queryset)
        if page is not None:
            serializer = self.get_serializer(page, many=True)
            return self.get_paginated_response(serializer.data)

        serializer = self.get_serializer(queryset, many=True)
        return Response(serializer.data)
