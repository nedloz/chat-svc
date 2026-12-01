import uuid

from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import ChatMessage, Feedback


class FeedbackRepository:
    def __init__(self, db: AsyncSession):
        self.db = db

    async def upsert_feedback(
        self,
        *,
        message_id: uuid.UUID,
        user_id: uuid.UUID,
        helpful: bool | None,
    ) -> None:
        # Оценивать можно только собственные ответы ассистента.
        result = await self.db.execute(
            select(ChatMessage.id).where(
                ChatMessage.id == message_id,
                ChatMessage.user_id == user_id,
                ChatMessage.role == "assistant",
            )
        )

        if result.scalar_one_or_none() is None:
            raise ValueError("Сообщение не найдено или недоступно")

        # null означает снятие оценки.
        if helpful is None:
            await self.db.execute(
                delete(Feedback).where(
                    Feedback.message_id == message_id,
                    Feedback.user_id == user_id,
                )
            )
            return

        # Добавляем оценку или обновляем существующую.
        stmt = insert(Feedback).values(
            id=uuid.uuid4(),
            message_id=message_id,
            user_id=user_id,
            helpful=helpful,
        )

        stmt = stmt.on_conflict_do_update(
            index_elements=[Feedback.message_id, Feedback.user_id],
            set_={"helpful": helpful},
        )

        await self.db.execute(stmt)
