from rest_framework.throttling import SimpleRateThrottle


class _IPScopedRateThrottle(SimpleRateThrottle):
    def get_cache_key(self, request, view):
        return self.cache_format % {
            'scope': self.scope,
            'ident': self.get_ident(request),
        }


class PaymentCreateRateThrottle(_IPScopedRateThrottle):
    scope = 'payment_create'


class PaymentVerifyRateThrottle(_IPScopedRateThrottle):
    scope = 'payment_verify'


class PaymentStatusRateThrottle(_IPScopedRateThrottle):
    scope = 'payment_status'


class PaymentManualUPIRateThrottle(_IPScopedRateThrottle):
    scope = 'payment_upi_utr'
