# Digital Learning Platform – Initial Project Structure

This workspace is currently scaffolded for the first development milestone only.

## Folder Structure

```
Digital learning platform/
├── database/
│   └── schema.sql
├── docs/
│   ├── er_diagram.md
│   └── project_structure.md
└── static/
    ├── css/
    ├── js/
    └── uploads/
```

## What is included

- `database/schema.sql` : complete MySQL `CREATE TABLE` statements and indexes.
- `docs/er_diagram.md` : relationship overview, table purpose, and key constraints.
- `static/` : reserved for CSS, JavaScript, and uploaded media assets in later phases.

## Planned backend structure for the next milestone

When approved, the next phase will add:

- `app.py`
- `config.py`
- `models/`
- `routes/`
- `templates/`
- `requirements.txt`
- `README.md`
- Flask Blueprints and MySQL connection logic
