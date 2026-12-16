from tortoise import migrations
from tortoise.indexes import Index
from tortoise.migrations import operations as ops


class Migration(migrations.Migration):
    dependencies = [('models', '0073_auto_20261216_1825')]

    initial = False

    operations = [
        ops.RemoveIndex(
            model_name='MessageRef',
            name=None,
            fields=['peer_id', 'scheduled_by_user_id'],
        ),
        ops.AddIndex(
            model_name='MessageRef',
            index=Index(fields=['peer_id', 'scheduled_by_user_id']),
        ),
    ]
