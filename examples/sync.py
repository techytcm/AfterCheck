import os

from aftercheck import AfterCheck

with AfterCheck(os.environ["AFTERCHECK_URL"], os.environ["AFTERCHECK_API_KEY"]) as client:
    print(
        client.track(
            event="payment.success",
            reference="order-1042-line-1",
            event_id="payment-1042-line-1-paid",
            metadata={"course_id": "python-101"},
        )
    )
    print(
        client.track(
            event="course.enrolled",
            reference="order-1042-line-1",
            event_id="enrollment-8831-created",
        )
    )
with AfterCheck(os.environ["AFTERCHECK_URL"], os.environ["AFTERCHECK_INLINE_KEY"]) as client:
    print(
        client.track(
            event="order.paid",
            reference="order-2873",
            event_id="order-2873-paid",
            expect="shipment.created",
            timeout="5m",
        )
    )
