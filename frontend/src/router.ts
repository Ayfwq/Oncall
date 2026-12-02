import { createRouter, createWebHistory } from 'vue-router'

const router = createRouter({
  history: createWebHistory(),
  routes: [
    { path: '/', component: () => import('./views/ChatView.vue') },
    { path: '/incidents', component: () => import('./views/IncidentsView.vue') },
    { path: '/incidents/:id', component: () => import('./views/IncidentDetailView.vue') },
    { path: '/projects', component: () => import('./views/ProjectsView.vue') },
    { path: '/servers', redirect: { path: '/projects', query: { manage: 'servers' } } },
    { path: '/projects/:id', component: () => import('./views/ProjectDetailView.vue') },
    { path: '/knowledge', component: () => import('./views/KnowledgeView.vue') },
    { path: '/models', redirect: '/settings' },
    { path: '/settings', component: () => import('./views/SettingsView.vue') },
  ],
})

export default router
