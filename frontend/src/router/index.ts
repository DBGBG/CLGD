import { createRouter, createWebHistory } from 'vue-router'
import Layout from '@/components/Layout.vue'

const router = createRouter({
  history: createWebHistory(),
  routes: [
    {
      path: '/',
      component: Layout,
      redirect: '/dashboard',
      children: [
        {
          path: 'dashboard',
          name: 'Dashboard',
          component: () => import('@/views/Dashboard.vue'),
          meta: { title: '主控界面' },
        },
        /*
        {
          path: 'monitor',
          name: 'Monitor',
          component: () => import('@/views/Monitor.vue'),
          meta: { title: '参数监控' },
        },
        */
        {
          path: 'history',
          name: 'HistoryChart',
          component: () => import('@/views/HistoryChart.vue'),
          meta: { title: '历史曲线' },
        },
        {
          path: 'alarm',
          name: 'Alarm',
          component: () => import('@/views/Alarm.vue'),
          meta: { title: '报警管理' },
        },
        {
          path: 'roller-status',
          name: 'RollerStatus',
          component: () => import('@/views/RollerStatus.vue'),
          meta: { title: '辊道状态' },
        },
        {
          path: 'ledger',
          name: 'Ledger',
          component: () => import('@/views/Ledger.vue'),
          meta: { title: '设备台账' },
        },
        {
          path: 'thresholds',
          name: 'ThresholdConfig',
          component: () => import('@/views/ThresholdConfig.vue'),
          meta: { title: '阈值配置' },
        },
        /*
        {
          path: 'report',
          name: 'Report',
          component: () => import('@/views/Report.vue'),
          meta: { title: '报表查询' },
        },
        */
      ],
    },
  ],
})

export default router
