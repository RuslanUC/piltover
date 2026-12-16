from tortoise import migrations
from tortoise.indexes import Index
from tortoise.migrations import operations as ops


class Migration(migrations.Migration):
    dependencies = [('models', '0072_auto_20260915_1001')]

    initial = False

    operations = [
        ops.AddIndex(
            model_name='ChannelUpdate',
            index=Index(fields=['channel_id', 'pts']),
        ),
    ]
