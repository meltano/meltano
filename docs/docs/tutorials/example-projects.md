---
title: Example Meltano Projects
description: Learn how others are using Meltano by viewing their production Meltano projects.
layout: doc
---
If you have a production project that you'd like to add please open a [Pull Request](https://github.com/meltano/meltano/edit/main/docs/src/_tutorials/example-projects.md).

We group example projects into three categories:
1. Simpler examples usually solving one problem
2. Complete sandbox projects to play around with

### 1. Simple Meltano example projects

The following Meltano projects are designed to illustrate a solution to one problem, like how to add SQLFluff as dbt linter. If you're looking for hints on a specific problem, go through this list.

- **[Meltano & SQLFluff for dbt](https://gitlab.com/rabidaudio/meltano-sqlfluff-example)** - A simple project setting up SQLFluff via meltano as a linter for dbt (also via Meltano).
- **[Data Stack 4 Fun & Nonprofits](https://github.com/andrewcstewart/ds4fnp)** - A larger setup accompanied by a tutorial series setting up Meltano, Gitpod, dbt and superset.
- **[Meltano Getting Started Project](https://github.com/meltano/demo-project)** - If you follow the getting started doc part, this will be the resulting Meltano project.
<!-- - **[Advanced dbt orchestration with Meltano + Airflow](https://github.com/pnadolny13/meltano_example_implementations/tree/main/meltano_projects/dbt_orchestration)** - A self-contained Meltano project using Airflow to orchestrate a variation of the dbt jaffle shop project using tap-csv along with an experimental Airflow DAG generator that translates each dbt model into a Airflow task in your DAG, for finer grain control. There also is a [video demonstrating this dbt & Airflow project in action](https://www.youtube.com/watch?v=pNGJ96HOioM&t=919s). -->
<!-- - **[Matatika GitHub Analytics](https://github.com/Matatika/github-analytics)** - A Meltano project for GitHub built to run out of the box with the Matatika utility plugin allowing users to have a UI, an orchestrator and some insights into their data. You can see the project in action in [this video](https://www.youtube.com/watch?v=p67VBQaJAX0). This project also works as a stand alone Meltano project. -->

### 2. Sandbox projects

The following projects are beginner projects with mocks, local CSVs, local databases to make them self-contained. A great place to peek into if you want to see Meltano projects in action for the first time and play around with basic functionality like extracting a CSV and loading it into a database.

- **[Meltano dbt Jaffle shop](https://github.com/meltano/jaffle-shop-template)** - The dbt Jaffle Shop project placed in a Meltano context, with local DuckDB, completely self-contained.
- **[Meltano Extract Load Example](https://github.com/sbalnojan/meltano-example-el)** - A simple AWS S3 CSV extract and load into a PostgreSQL database. All mocked and completely self-contained.
- **[Meltano DB -> DB Example](https://github.com/sbalnojan/meltano-example-el-db)** - A simple extract from a Postgres database and load into a second Postgres database. All mocked and completely self-contained.
