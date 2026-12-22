---
title: Roles and Entities
---

# Roles and entities in an organization account

This section describes the various types of roles and
entities that can exist within an organization.

## Entities

* **Organization**: An entity that groups together users from an
organization and the packages they  publish and manage.
* **Team**: A group of organization members that can be assigned a project
role together. A team can have different roles on different projects.
* **Member**: Each individual user in an organization is considered
to be a member of the organization. Members make up the team and organization.

## Roles

Each user is assigned a role within the organization. Depending on the role,
they have permission to carry out a set of operations.

### Organization roles

* **Owner**: An owner can manage members in an organization or a team,
assign roles to members, assign  permissions to a team,
manage projects and billing.

* **Manager**: A manager can create and manage teams and add projects to the
organization. Project access depends on their project roles and team memberships.

* **Member**: A member can access projects for which they have a project role,
either directly or through a team.

* **Billing manager**: A billing manager can manage billing details,
download invoices/receipts,
renew and cancel subscriptions for an organization

### Project roles

A team or individual user can manage a project as a collaborator.

* **Maintainer**: A collaborator assigned this role can
upload releases for a project

* **Owner**: A collaborator assigned this role can manage
the project and collaborators for the project

This table summarizes the permissions granted by organization roles alone.

| Action | Member | Manager | Owner | Billing Manager |
| ---------------------------------- | ------ | ------ | ------ | ------ |
| View organization/teams            | &check;| &check;| &check;| &check;|
| Create/manage teams                | &#9746;| &check;| &check;| &#9746;|
| Invite/manage organization members | &#9746;| &#9746;| &check;| &#9746;|
| Delete the organization            | &#9746;| &#9746;| &check;| &#9746;|
| Manage organization billing        | &#9746;| &#9746;| &check;| &check;|
| Create new projects                | &#9746;| &check;| &check;| &#9746;|
| Delete projects                    | &#9746;| &#9746;| &check;| &#9746;|

The table describes organization roles. A project Owner role granted directly
or through a team also permits a user to delete that project. Conversely,
organization membership alone does not grant access to every project.

## How project permissions combine

Project access can come from a direct project role, one or more team roles,
or organization ownership. An organization Owner has Owner permissions on all
projects in the organization. Other organization roles do not by themselves
grant a project role. A Manager can manage teams, including their membership,
so consider that ability when deciding who should be a Manager.

Permissions from these sources combine. For example, a user who is a direct
Maintainer and a member of a team with the Owner role has Owner permissions.
A less privileged role does not restrict access granted by another role.
Project status and organization standing can also restrict available actions.

For example, suppose an organization has two projects and two teams:

| Team | Members | Project role |
| --- | --- | --- |
| Team 1 | Alice, Bob | Maintainer on Project 1 |
| Team 2 | Bob, Carol | Maintainer on Project 2 |

If these are their only sources of project access, Alice can upload to Project 1,
Carol can upload to Project 2, and Bob can upload to both. These assignments do
not prevent Alice or Carol from having access through a direct role, another
team, or organization ownership.

## Review and manage access

When an existing project is added to an organization, its individual project
collaborators generally keep their roles. The person adding the project has
their individual project Owner role removed if they have one. Organization
Owners still have access through their organization role; Managers need another
project role to retain access.

To check access, a project Owner can review the project's collaborators. An
organization Owner or Manager can also review team membership; an organization
member can view the organization's people and teams:

1. Open the project's **Manage** page and select **Collaborators**. Review the
   individual collaborators, pending invitations, team roles, and the organization
   owners shown there.
2. For each team with a project role, open the team and review its **Members**.
   Also check the organization's **People** page for organization owners.
3. Ask a project Owner to remove or change unwanted project roles, and an
   organization Owner or Manager to change team memberships. Removing one role
   does not remove access granted through another source.

Compare all of these sources to determine each person's access. If a project
Owner is not an organization member, they may need an organization member to
check the people and team pages.

See [Project actions](actions/project-actions.md) and
[Team actions](actions/team-actions.md) for the management steps.

## Automated publishing

A [Trusted Publisher](../trusted-publishers/adding-a-publisher.md) can be
configured for a project to publish from an authorized workflow without a
PyPI team for that workflow. People still need appropriate project permissions
to manage the project and its publisher configuration, which project Owners can
review on the project's **Publishing** page. Projects that use
automated publishing and projects that use individual API tokens can coexist
in the same organization; review their access and credentials separately.
