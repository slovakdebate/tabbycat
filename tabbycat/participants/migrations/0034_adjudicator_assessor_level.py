from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('participants', '0033_adjudicator_is_online'),
    ]

    operations = [
        migrations.AddField(
            model_name='adjudicator',
            name='assessor_level',
            field=models.FloatField(blank=True, help_text='Leave empty if this adjudicator is not an assessor. An assessor is expected to give feedback on the adjudicators on their panel whose base score is below this level, when the feedback configuration is set to assessors.', null=True, verbose_name='assessor level'),
        ),
    ]
