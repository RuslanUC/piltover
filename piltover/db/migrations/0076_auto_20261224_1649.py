from tortoise import migrations
from tortoise.indexes import Index
from tortoise.migrations import operations as ops


class Migration(migrations.Migration):
    dependencies = [('models', '0075_auto_20261223_1840')]

    initial = False

    operations = [
        ops.AddIndex(
            model_name='ChatParticipant',
            index=Index(fields=['channel_id', 'invited_at']),
        ),
        ops.AddIndex(
            model_name='ChatParticipant',
            index=Index(fields=['chat_id', 'invited_at']),
        ),
    ]
