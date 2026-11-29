/**
 * Admin routes.
 *
 * Everything here is `role: 'admin'`: the inspector list with per-account
 * storage usage and the activate/deactivate switch, the create-inspector form,
 * and the read-only overview of every project on the installation.
 *
 * A single `role` value is enough - unlike the project routes an Admin never
 * shares these screens with an Inspector, since an Inspector's view of their
 * own projects already exists at `/dashboard`.
 */

import type { RouteRecordRaw } from 'vue-router'

import { placeholder } from '../placeholder'
import { ROUTE_NAMES } from './names'

export const adminRoutes: RouteRecordRaw[] = [
  {
    path: '/admin',
    name: ROUTE_NAMES.admin,
    component: () => import('@/layouts/AdminLayout.vue'),
    // The inspector list is the Admin landing screen, so `/admin` and the
    // role-based redirect from `/` both end up here. Declared on the parent so
    // it also fires for `{ name: 'admin' }` - see the note in inspector.ts.
    redirect: { name: ROUTE_NAMES.adminInspectors },
    meta: {
      requiresAuth: true,
      role: 'admin',
      titleKey: 'pageTitles.administration',
    },
    children: [
      {
        path: 'inspectors',
        name: ROUTE_NAMES.adminInspectors,
        component: () => import('@/views/admin/AdminInspectorsView.vue'),
        meta: { titleKey: 'pageTitles.inspectors' },
      },
      {
        path: 'inspectors/new',
        name: ROUTE_NAMES.adminInspectorNew,
        component: () => import('@/views/admin/AdminInspectorCreateView.vue'),
        meta: { titleKey: 'pageTitles.newInspector' },
      },
      {
        // Declared after `inspectors/new` on purpose: the static segment has to
        // be matched first, or `new` would be read as a user id.
        path: 'inspectors/:userId',
        name: ROUTE_NAMES.adminInspectorDetail,
        component: () => import('@/views/admin/AdminInspectorsView.vue'),
        props: true,
        meta: { titleKey: 'pageTitles.inspector' },
      },
      {
        path: 'projects',
        name: ROUTE_NAMES.adminProjects,
        component: placeholder('AdminProjectListView'),
        meta: { titleKey: 'pageTitles.allProjects' },
      },
    ],
  },
]
