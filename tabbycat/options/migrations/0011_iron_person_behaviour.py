from django.db import migrations


class Migration(migrations.Migration):

    dependencies = [
        ('options', '0010_teams_in_debate'),
    ]

    operations = [
        migrations.RunSQL(
            "UPDATE options_tournamentpreferencemodel "
            "SET name='iron_person_behaviour', "
            "raw_value=CASE WHEN raw_value='False' THEN 'exclude' ELSE 'count' END "
            "WHERE section='scoring' AND name='teamscore_includes_ghosts';",
            "UPDATE options_tournamentpreferencemodel "
            "SET name='teamscore_includes_ghosts', "
            "raw_value=CASE WHEN raw_value='exclude' THEN 'False' ELSE 'True' END "
            "WHERE section='scoring' AND name='iron_person_behaviour';",
        ),
    ]
