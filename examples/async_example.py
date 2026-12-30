import asyncio
import os

from aftercheck import AsyncAfterCheck


async def main():
    async with AsyncAfterCheck(
        os.environ["AFTERCHECK_URL"], os.environ["AFTERCHECK_API_KEY"]
    ) as client:
        print(
            await client.track(
                event="payment.success",
                reference="order-1042-line-1",
                event_id="payment-1042-line-1-paid",
                metadata={"course_id": "python-101"},
            )
        )
        print(
            await client.track(
                event="course.enrolled",
                reference="order-1042-line-1",
                event_id="enrollment-8831-created",
            )
        )


asyncio.run(main())
