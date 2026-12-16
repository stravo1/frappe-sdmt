<div align="center" markdown="1">
	<img src=".github/framework-logo-new.svg" width="80" height="80"/>
	<h1>Frappe Framework</h1>

 **Low Code Web Framework For Real World Applications, In Python And JavaScript**
</div>

<div align="center">
	<a target="_blank" href="LICENSE" title="License: MIT"><img src="https://img.shields.io/badge/License-MIT-success.svg"></a>
	<a href="https://codecov.io/gh/frappe/frappe"><img src="https://codecov.io/gh/frappe/frappe/branch/develop/graph/badge.svg?token=XoTa679hIj"/></a>
</div>
<div align="center">
	<img src=".github/hero-image.png" alt="Hero Image" />
</div>
<div align="center">
    <a href="https://frappe.io/framework">Website</a>
    -
    <a href="https://docs.frappe.io/framework">Documentation</a>
</div>

## How frappe-sdmt differs from Frappe

frappe-sdmt (single-database multi-tenant Frappe) is a copy of Frappe `develop` at `b5d14bb` that can keep many sites in one Postgres database, called a **cell**. Each site is a tenant, so a new site costs rows, not a new database. Apps keep the same Frappe API, and `frappe.local.site` keeps its meaning. A site outside a cell works as in Frappe. The history starts from one squashed commit of upstream, so upstream changes come in by cherry-pick, not by merge.

How a cell works:

- **Isolation in the database:** shared tables have a `tenant` column with Postgres row-level security, and each site connects with its own Postgres role. A missed filter in Python code cannot return the rows of another site.
- **Customization:** a site's custom DocTypes go in its own schema. Custom Fields on standard DocTypes go in a JSONB column, `_custom`, so one site's fields do not change what other sites see.
- **Routing:** a registry in the cell finds the site of each request from its host, including the domains that a site adds.
- **Shared meta:** the meta of a standard DocType is stored once for each app and cached once for each cell.
- **Limits for each site:** statement timeout, request time, concurrent requests, queued jobs and Server Script CPU time, set in the cell config.
- **Commands:** `new-cell`, `drop-cell`, `migrate-cell` (the shared schema once, then each site's patches; a stopped run resumes), `export-cell-site`, `import-cell-site`, `move-cell-site` and `clear-cell-cache`.

Rules and limits:

- Cells run on Postgres only.
- All sites of a cell run the same app versions.
- A cell site does not run in developer mode. Develop apps on a site outside a cell.
- Apps must follow the app contract: for example, no module-level caches of site data, no DDL at runtime, and no schema-qualified SQL.
- A Redis cache hash has one TTL, so frappe-sdmt runs on the Redis 7.0 of Ubuntu and Debian.

### Set up a bench

What a server needs, apart from Frappe's usual packages:

- **Python 3.14** (`requires-python = ">=3.14,<3.15"`). Ubuntu 24.04 has 3.12, so install 3.14 with [uv](https://docs.astral.sh/uv/) (`uv python install 3.14`) and give its path to `bench init --python`.
- **The MySQL client headers**, also when every site is on Postgres. frappe-sdmt still installs `mysqlclient`, which builds from source. On Ubuntu and Debian: `apt install default-libmysqlclient-dev pkg-config`.
- **Node 24** or later (`engines` in `package.json`).
- **Postgres 16** for cells, and **Redis 7.0** (see above).

To use a branch of this repository: `bench init --frappe-path https://github.com/stravo1/frappe-sdmt --frappe-branch <branch> --python <path to python3.14> <bench>`.

The Socket.IO server listens on `127.0.0.1` (Frappe listens on every interface). The proxy in front of it, on the same server, is the public side. If the proxy runs on another host or container, set `socketio_host` in `common_site_config.json` (or `FRAPPE_SOCKETIO_HOST`) to `0.0.0.0`.

[pilot-sdmt](https://github.com/stravo1/pilot-sdmt) manages the cells, and [builder-sdmt](https://github.com/stravo1/builder-sdmt) is Builder made ready for cells.

## Frappe Framework
Full-stack web application framework that uses Python and MariaDB on the server side and a tightly integrated client side library. Built for ERPNext.

## Philosophy

> The best code is the one that is not written

Started in 2005, Frappe Framework was inspired by the Semantic Web. The "big idea" behind semantic web was of a framework that not only described how information is shown (like headings, body etc), but also what it means, like name, address etc.

By creating a web framework that allowed for easy definition of metadata, it made building complex applications easy. Applications are usually designed around how users interact with a system, but not based on semantics of the underlying system. Applications built on semantics end up being much more consistent and extensible. 

The first application built on Framework was ERPNext, a beast with more than 700 object types. Framework is not for the light hearted - it is not the first thing you might want to learn if you are beginning to learn web programming, but if you are ready to do real work, then Framework is the right tool for the job.

### Key Features

- **Full-Stack Framework**: Frappe covers both front-end and back-end development, allowing developers to build complete applications using a single framework.

- **Built-in Admin Interface**: Provides a pre-built, customizable admin dashboard for managing application data, reducing development time and effort.

- **Role-Based Permissions**: Comprehensive user and role management system to control access and permissions within the application.

- **REST API**: Automatically generated RESTful API for all models, enabling easy integration with other systems and services.

- **MCP Server**: Gives agents tools to discover schemas, read and change documents, and call existing methods as a site user.

- **Customizable Forms and Views**: Flexible form and view customization using server-side scripting and client-side JavaScript.

- **Report Builder**: Powerful reporting tool that allows users to create custom reports without writing any code.

<details>
<summary>Screenshots</summary>

![List View](.github/fw-list-view.png)
![Form View](.github/fw-form-view.png)
![Role Permission Manager](.github/fw-rpm.png)
</details>

## Production Setup

### Managed Hosting

You can try [Frappe Cloud](https://frappecloud.com), a simple, user-friendly and sophisticated [open-source](https://github.com/frappe/press) platform to host Frappe applications with peace of mind.

It takes care of installation, setup, upgrades, monitoring, maintenance and support of your Frappe deployments. It is a fully featured developer platform with an ability to manage and control multiple Frappe deployments.

<div>
    <a href="https://frappecloud.com/" target="_blank">
        <picture>
            <source media="(prefers-color-scheme: dark)" srcset="https://frappe.io/files/try-on-fc-white.png">
            <img src="https://frappe.io/files/try-on-fc-black.png" alt="Try on Frappe Cloud" height="28" />
        </picture>
    </a>
</div>

### Self Hosting

### Docker
Prerequisites: docker, docker-compose, git. Refer [Docker Documentation](https://docs.docker.com) for more details on Docker setup.

Run the following commands:

```
git clone https://github.com/frappe/frappe_docker
cd frappe_docker
docker compose -f pwd.yml up -d
```

After a couple of minutes, site should be accessible on your localhost port: 8080. Use below default login credentials to access the site.
- Username: Administrator
- Password: admin

See [Frappe Docker](https://github.com/frappe/frappe_docker?tab=readme-ov-file#to-run-on-arm64-architecture-follow-this-instructions) for ARM based docker setup.

## Development Setup
### Manual Install

The Easy Way: our install script for bench will install all dependencies (e.g. MariaDB). See https://github.com/frappe/bench for more details.

New passwords will be created for the Frappe "Administrator" user, the MariaDB root user, and the frappe user (the script displays the passwords and saves them to ~/frappe_passwords.txt).

### Local

To setup the repository locally follow the steps mentioned below:

1. Setup bench by following the [Installation Steps](https://docs.frappe.io/framework/user/en/installation) and start the server
   ```
   bench start
   ```

2. In a separate terminal window, run the following commands:
   ```
   # Create a new site
   bench new-site frappe.localhost
   ```

3. Open the URL `http://frappe.localhost:8000/app` in your browser, you should see the app running

## Learning and community

1. [Frappe School](https://frappe.school) - Learn Frappe Framework and ERPNext from the various courses by the maintainers or from the community.
2. [Official documentation](https://docs.frappe.io/framework) - Extensive documentation for Frappe Framework.
3. [Discussion Forum](https://discuss.frappe.io/) - Engage with community of Frappe Framework users and service providers.
4. [buildwithhussain.com](https://buildwithhussain.com) - Watch Frappe Framework being used in the wild to build world-class web apps.

## Contributing

1. [Issue Guidelines](https://github.com/frappe/erpnext/wiki/Issue-Guidelines)
1. [Report Security Vulnerabilities](https://frappe.io/security)
1. [Pull Request Requirements](https://github.com/frappe/erpnext/wiki/Contribution-Guidelines)
2. [Translations](https://crowdin.com/project/frappe)

<br>
<br>
<div align="center">
	<a href="https://frappe.io" target="_blank">
		<picture>
			<source media="(prefers-color-scheme: light)" srcset="https://frappe.io/files/Frappe-black.png">
			<source media="(prefers-color-scheme: dark)" srcset="https://frappe.io/files/Frappe-white.png">
			<img src="https://frappe.io/files/Frappe-black.png" alt="Frappe Technologies" height="28"/>
		</picture>
	</a>
</div>
