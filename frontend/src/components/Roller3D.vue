<template>
  <div class="roller-3d-wrapper">
    <!-- 扫描线效果 -->
    <div class="scan-line"></div>
    <!-- 网格遮罩 -->
    <div class="grid-overlay"></div>

    <!-- 顶部 HUD 数据面板 -->
    <div class="hud-top">
      <div class="hud-title">
        <div class="hud-title-icon"></div>
        <span class="hud-title-text">层冷辊道三维监控</span>
        <div class="hud-title-glow"></div>
      </div>
      <div class="hud-stats">
        <div class="stat-item">
          <div class="stat-label">总辊道数</div>
          <div class="stat-value total">{{ actualCount }}</div>
        </div>
        <div class="stat-separator"></div>
        <div class="stat-item">
          <div class="stat-label">正常运行</div>
          <div class="stat-value normal">{{ normalCount }}</div>
        </div>
        <div class="stat-item">
          <div class="stat-label">卡阻预警</div>
          <div class="stat-value warning">{{ warningCount }}</div>
        </div>
        <div class="stat-item">
          <div class="stat-label">故障报警</div>
          <div class="stat-value fault">{{ faultCount }}</div>
        </div>
      </div>
      <div class="hud-time">{{ currentTime }}</div>
    </div>

    <!-- 3D Canvas -->
    <div ref="container" class="roller-3d-container"></div>

    <!-- 霓虹悬浮卡片 -->
    <div ref="tooltip" class="roller-tooltip neon-card" style="display: none;">
      <div class="neon-card-border"></div>
      <div class="tooltip-content">
        <div class="tooltip-name"></div>
        <div class="tooltip-current"></div>
        <div class="tooltip-status"></div>
      </div>
    </div>

    <!-- 底部霓虹图例 -->
    <div class="status-legend neon-legend">
      <div class="legend-title">状态监控</div>
      <div class="legend-items">
        <div class="legend-item">
          <span class="legend-dot normal"></span>
          <span class="legend-text">正常运行</span>
        </div>
        <div class="legend-item">
          <span class="legend-dot warning"></span>
          <span class="legend-text">卡阻预警</span>
        </div>
        <div class="legend-item">
          <span class="legend-dot fault"></span>
          <span class="legend-text">故障报警</span>
        </div>
        <div class="legend-item">
          <span class="legend-dot stopped"></span>
          <span class="legend-text">停机</span>
        </div>
      </div>
    </div>
  </div>
</template>

<script setup lang="ts">
import { ref, onMounted, onUnmounted } from 'vue'
import { getCurrentData, getSpeedData } from '@/api/dashboard'

declare const THREE: any

// 全局数据类型
declare global {
  interface Window {
    rollerData?: Array<{
      id: number
      instance_name: string
      current: number
      group: string
      speed?: number
    }>
  }
}

const TOTAL_ROLLERS = 36
const container = ref<HTMLDivElement>()
const tooltip = ref<HTMLDivElement>()
let scene: any, camera: any, renderer: any, group: any
let animationId: number
const rollers: any[] = []
const raycaster = new THREE.Raycaster()
const mouse = new THREE.Vector2()
const actualCount = ref(TOTAL_ROLLERS)
const normalCount = ref(0)
const warningCount = ref(0)
const faultCount = ref(0)
const currentTime = ref('')
let hoveredRoller: any = null

// HUD 时间更新
function updateTime() {
  const now = new Date()
  currentTime.value = now.toLocaleString('zh-CN', {
    year: 'numeric',
    month: '2-digit',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
    second: '2-digit'
  })
}
setInterval(updateTime, 1000)
updateTime()

onMounted(async () => {
  await fetchRealData()
  init3D()
  animate()
})

onUnmounted(() => {
  cancelAnimationFrame(animationId)
  renderer?.dispose()
})

async function fetchRealData() {
  try {
    const [currentRes, speedRes] = await Promise.all([getCurrentData(), getSpeedData()]) as any
    let speedMap: Record<number, number> = {}
    if (speedRes.data) {
      Object.values(speedRes.data).forEach((item: any) => {
        speedMap[item.attr_id] = item.speed
      })
    }
    if (currentRes.data) {
      window.rollerData = Object.values(currentRes.data).map((item: any) => ({
        id: item.id,
        instance_name: item.instance_name,
        current: item.current,
        group: item.group,
        speed: speedMap[item.attr_id] || 0,
      }))
    }
  } catch (error) {
    console.error('获取辊道数据失败:', error)
    window.rollerData = []
  }
}

// ===== 星空背景粒子 =====
const starParticles: any[] = []

function createStarField(sceneGroup: any) {
  const particleCount = 1500
  const geometry = new THREE.BufferGeometry()
  const positions = new Float32Array(particleCount * 3)
  const colors = new Float32Array(particleCount * 3)
  const sizes = new Float32Array(particleCount)

  for (let i = 0; i < particleCount; i++) {
    positions[i * 3] = (Math.random() - 0.5) * 400
    positions[i * 3 + 1] = Math.random() * 100 - 10
    positions[i * 3 + 2] = (Math.random() - 0.5) * 400

    const colorType = Math.random()
    if (colorType < 0.7) {
      colors[i * 3] = 0.3 + Math.random() * 0.3
      colors[i * 3 + 1] = 0.5 + Math.random() * 0.5
      colors[i * 3 + 2] = 1.0
    } else {
      colors[i * 3] = 0.8 + Math.random() * 0.2
      colors[i * 3 + 1] = 0.8 + Math.random() * 0.2
      colors[i * 3 + 2] = 1.0
    }
    sizes[i] = Math.random() * 2
  }

  geometry.setAttribute('position', new THREE.BufferAttribute(positions, 3))
  geometry.setAttribute('color', new THREE.BufferAttribute(colors, 3))
  geometry.setAttribute('size', new THREE.BufferAttribute(sizes, 1))

  const material = new THREE.PointsMaterial({
    size: 0.5,
    transparent: true,
    opacity: 0.8,
    vertexColors: true,
    blending: THREE.AdditiveBlending,
    depthWrite: false,
  })

  const particles = new THREE.Points(geometry, material)
  sceneGroup.add(particles)
  starParticles.push(particles)
}

// ===== 网格地面 =====
function createGridFloor(sceneGroup: any) {
  const gridHelper = new THREE.GridHelper(300, 60, 0x1a3a5c, 0x0d1b2a)
  gridHelper.position.y = -6
  sceneGroup.add(gridHelper)

  const planeGeo = new THREE.PlaneGeometry(300, 300)
  const planeMat = new THREE.MeshBasicMaterial({
    color: 0x020a1a,
    transparent: true,
    opacity: 0.9,
    side: THREE.DoubleSide,
  })
  const plane = new THREE.Mesh(planeGeo, planeMat)
  plane.rotation.x = -Math.PI / 2
  plane.position.y = -6.1
  sceneGroup.add(plane)
}

function createWearTexture(baseColor: string) {
  const canvas = document.createElement('canvas')
  canvas.width = 256
  canvas.height = 256
  const ctx = canvas.getContext('2d')!

  // 基础色
  ctx.fillStyle = baseColor
  ctx.fillRect(0, 0, 256, 256)

  // 氧化皮层：随机深色斑点（更浓更深）
  for (let i = 0; i < 80; i++) {
    const x = Math.random() * 256
    const y = Math.random() * 256
    const r = 3 + Math.random() * 18
    const alpha = 0.3 + Math.random() * 0.5
    ctx.fillStyle = `rgba(20, 15, 10, ${alpha})`
    ctx.beginPath()
    ctx.arc(x, y, r, 0, Math.PI * 2)
    ctx.fill()
  }

  // 磨损条纹：横向深浅不一（更明显）
  for (let i = 0; i < 40; i++) {
    const y = Math.random() * 256
    const h = 1 + Math.random() * 6
    const alpha = 0.15 + Math.random() * 0.3
    ctx.fillStyle = `rgba(80, 80, 80, ${alpha})`
    ctx.fillRect(0, y, 256, h)
  }

  // 灼烧变色区域：更大更明显
  for (let i = 0; i < 8; i++) {
    const x = Math.random() * 256
    const y = Math.random() * 256
    const r = 25 + Math.random() * 50
    const gradient = ctx.createRadialGradient(x, y, 0, x, y, r)
    gradient.addColorStop(0, 'rgba(150, 70, 20, 0.35)')
    gradient.addColorStop(1, 'rgba(150, 70, 20, 0)')
    ctx.fillStyle = gradient
    ctx.beginPath()
    ctx.arc(x, y, r, 0, Math.PI * 2)
    ctx.fill()
  }

  // 加工纹理：细密纵向条纹
  ctx.fillStyle = 'rgba(0, 0, 0, 0.05)'
  for (let i = 0; i < 256; i += 2) {
    ctx.fillRect(i, 0, 1, 256)
  }

  // 中心标记线
  ctx.fillStyle = '#ffffff'
  ctx.fillRect(0, 120, 256, 4)
  ctx.fillStyle = 'rgba(0, 0, 0, 0.3)'
  ctx.fillRect(0, 121, 256, 2)

  const texture = new THREE.CanvasTexture(canvas)
  texture.wrapS = THREE.RepeatWrapping
  texture.wrapT = THREE.RepeatWrapping
  return texture
}

function init3D() {
  if (!container.value) return

  const width = container.value.clientWidth
  const height = container.value.clientHeight || 500

  const rollerData = window.rollerData || []
  const groups = new Set(rollerData.map((r: any) => r.group))
  const groupArray = Array.from(groups).sort()

  const totalRollers = rollerData.length || TOTAL_ROLLERS
  actualCount.value = totalRollers

  const maxGroupSize = Math.max(...groupArray.map(g => rollerData.filter((r: any) => r.group === g).length), 1)
  const cameraZ = Math.max(55, maxGroupSize * 0.9 + 40)
  const cameraY = Math.max(25, maxGroupSize * 0.35)

  // Scene - 深邃科技暗色背景
  scene = new THREE.Scene()
  scene.background = new THREE.Color(0x02050a)
  scene.fog = new THREE.FogExp2(0x02050a, 0.003)

  // Camera - 电影感低角度
  camera = new THREE.PerspectiveCamera(40, width / height, 0.1, 1000)
  camera.position.set(-cameraZ * 0.3, cameraY * 0.4, cameraZ * 0.9)
  camera.lookAt(-cameraZ * 0.05, 0, 0)

  // Renderer
  renderer = new THREE.WebGLRenderer({ antialias: true })
  renderer.setSize(width, height)
  renderer.setClearColor(0x02050a, 1)
  renderer.shadowMap.enabled = true
  container.value.appendChild(renderer.domElement)

  // Lights - 科幻霓虹光照
  const ambientLight = new THREE.AmbientLight(0x0a1a3a, 0.6)
  scene.add(ambientLight)

  const dirLight = new THREE.DirectionalLight(0x4a90ff, 0.8)
  dirLight.position.set(50, 80, 50)
  dirLight.castShadow = true
  scene.add(dirLight)

  const pointLight = new THREE.PointLight(0x00aaff, 0.5, 200)
  pointLight.position.set(0, 20, 0)
  scene.add(pointLight)

  // Group
  group = new THREE.Group()
  scene.add(group)

  // 星空背景
  createStarField(scene)

  // 网格地面
  createGridFloor(scene)

  // 统计数据
  let nNormal = 0, nWarning = 0, nFault = 0

  // Rollers
  const ROLLER_SPACING = 3.0
  const groupMap: Record<string, any[]> = {}
  if (rollerData.length > 0) {
    rollerData.forEach((r: any) => {
      if (!groupMap[r.group]) groupMap[r.group] = []
      groupMap[r.group].push(r)
    })
  }

  const groupNames = Object.keys(groupMap).sort()
  const groupSpacing = 20

  groupNames.forEach((groupName, groupIdx) => {
    const groupRollers = groupMap[groupName]
    const groupTotalLength = groupRollers.length * ROLLER_SPACING
    const groupStartX = -groupTotalLength / 2 + ROLLER_SPACING / 2

    groupRollers.forEach((rollerDataItem: any, idx: number) => {
      const x = groupStartX + idx * ROLLER_SPACING
      const z = groupIdx * groupSpacing - ((groupNames.length - 1) * groupSpacing) / 2

      const current = rollerDataItem.current
      const isAlert = current > 8
      const isEarlyWarning = current > 6 && current <= 8
      const rollerSpeed = rollerDataItem.speed || 0
      const isStopped = current < 1.0 && rollerSpeed <= 5
      const isRunning = !isStopped && !isAlert

      // 状态统计
      if (isAlert) nFault++
      else if (isEarlyWarning) nWarning++
      else if (!isStopped) nNormal++

      // 状态颜色定义
      let statusColor: number, glowColor: number, statusStr: string
      if (isAlert) {
        statusColor = 0xff1a1a
        glowColor = 0xff0000
        statusStr = '故障'
      } else if (isEarlyWarning) {
        statusColor = 0xffaa00
        glowColor = 0xffaa00
        statusStr = '预警'
      } else if (isStopped) {
        statusColor = 0x666666
        glowColor = 0x333333
        statusStr = '停机'
      } else {
        statusColor = 0x00aaff
        glowColor = 0x00aaff
        statusStr = '正常'
      }

      // Roller body - 霓虹发光材质 + 磨损纹理
      const geometry = new THREE.CylinderGeometry(1.4, 1.4, 12, 32)
      const wearTexture = createWearTexture('#' + statusColor.toString(16).padStart(6, '0'))
      const material = new THREE.MeshPhongMaterial({
        color: statusColor,
        emissive: glowColor,
        emissiveIntensity: isAlert ? 1.0 : (isEarlyWarning ? 0.8 : 0.3),
        shininess: 100,
        specular: 0x444444,
        map: wearTexture,
      })
      const roller = new THREE.Mesh(geometry, material)
      roller.position.set(x, 0, z)
      roller.rotation.x = Math.PI / 2
      roller.castShadow = true
      roller.userData = {
        id: rollerDataItem.id,
        name: rollerDataItem.instance_name,
        current: current.toFixed(2),
        status: statusStr,
        group: groupName,
        speed: isRunning ? 0.08 + Math.random() * 0.03 : 0,
        originalScale: new THREE.Vector3(1, 1, 1),
        isHovered: false,
      }
      group.add(roller)
      rollers.push(roller)
    })
  })

  // 更新统计
  normalCount.value = nNormal
  warningCount.value = nWarning
  faultCount.value = nFault

  // Mouse interaction - 悬停高亮
  renderer.domElement.addEventListener('mousemove', (e: MouseEvent) => {
    const rect = renderer.domElement.getBoundingClientRect()
    mouse.x = ((e.clientX - rect.left) / rect.width) * 2 - 1
    mouse.y = -((e.clientY - rect.top) / rect.height) * 2 + 1
    raycaster.setFromCamera(mouse, camera)
    const intersects = raycaster.intersectObjects(rollers)

    // 恢复之前悬停的辊道
    if (hoveredRoller && hoveredRoller !== (intersects.length > 0 ? intersects[0].object : null)) {
      hoveredRoller.scale.set(1, 1, 1)
      hoveredRoller.material.emissiveIntensity = hoveredRoller.userData.status === '故障' ? 1.0 :
        (hoveredRoller.userData.status === '预警' ? 0.8 : 0.3)
      hoveredRoller = null
    }

    if (intersects.length > 0) {
      const data = intersects[0].object.userData
      hoveredRoller = intersects[0].object
      // 悬停高亮放大
      hoveredRoller.scale.set(1.3, 1.3, 1.3)
      hoveredRoller.material.emissiveIntensity = 2.0

      if (tooltip.value) {
        tooltip.value.style.display = 'block'
        tooltip.value.style.left = (e.clientX - rect.left + 15) + 'px'
        tooltip.value.style.top = (e.clientY - rect.top + 15) + 'px'
        tooltip.value.querySelector('.tooltip-name')!.textContent = data.name
        tooltip.value.querySelector('.tooltip-current')!.textContent = `电流: ${data.current}A`
        tooltip.value.querySelector('.tooltip-status')!.textContent = `状态: ${data.status}`
        renderer.domElement.style.cursor = 'pointer'
      }
    } else if (tooltip.value) {
      tooltip.value.style.display = 'none'
      renderer.domElement.style.cursor = 'default'
    }
  })

  renderer.domElement.addEventListener('wheel', (e: WheelEvent) => {
    camera.position.z += e.deltaY * 0.1
    camera.position.z = Math.max(40, Math.min(120, camera.position.z))
  })
}

function animate() {
  animationId = requestAnimationFrame(animate)

  // Rotate rollers - 正常快速旋转，预警慢速旋转，故障/停机停止
  rollers.forEach((roller) => {
    if (roller.userData.status === '正常') {
      roller.rotateOnAxis(new THREE.Vector3(0, 1, 0), -roller.userData.speed)
    } else if (roller.userData.status === '预警') {
      roller.rotateOnAxis(new THREE.Vector3(0, 1, 0), -roller.userData.speed * 0.3)
    }
  })

  // 星空粒子缓慢流动
  starParticles.forEach((particles) => {
    const positions = particles.geometry.attributes.position.array as Float32Array
    for (let i = 0; i < positions.length; i += 3) {
      positions[i + 1] += 0.01
      if (positions[i + 1] > 90) {
        positions[i + 1] = -10
      }
    }
    particles.geometry.attributes.position.needsUpdate = true
  })

  renderer?.render(scene, camera)
}
</script>

<style scoped>
.roller-3d-wrapper {
  position: relative;
  width: 100%;
  height: 100vh;
  background: #02050a;
  overflow: hidden;
}

.roller-3d-container {
  position: absolute;
  top: 0;
  left: 0;
  width: 100%;
  height: 100%;
  z-index: 1;
}

/* 扫描线效果 */
.scan-line {
  position: absolute;
  top: 0;
  left: 0;
  width: 100%;
  height: 100%;
  background: linear-gradient(
    to bottom,
    transparent 50%,
    rgba(0, 170, 255, 0.03) 50%
  );
  background-size: 100% 4px;
  pointer-events: none;
  z-index: 5;
  animation: scanMove 3s linear infinite;
}

@keyframes scanMove {
  0% { transform: translateY(-100%); }
  100% { transform: translateY(100vh); }
}

/* 网格遮罩 */
.grid-overlay {
  position: absolute;
  top: 0;
  left: 0;
  width: 100%;
  height: 100%;
  background:
    linear-gradient(90deg, rgba(0, 170, 255, 0.03) 1px, transparent 1px),
    linear-gradient(rgba(0, 170, 255, 0.03) 1px, transparent 1px);
  background-size: 50px 50px;
  pointer-events: none;
  z-index: 4;
}

/* HUD 顶部数据面板 */
.hud-top {
  position: absolute;
  top: 0;
  left: 0;
  width: 100%;
  padding: 16px 24px;
  display: flex;
  justify-content: space-between;
  align-items: center;
  background: linear-gradient(180deg, rgba(2, 5, 10, 0.95) 0%, rgba(2, 5, 10, 0.7) 60%, transparent 100%);
  border-bottom: 1px solid rgba(0, 170, 255, 0.2);
  z-index: 10;
  pointer-events: none;
}

.hud-title {
  display: flex;
  align-items: center;
  gap: 12px;
}

.hud-title-icon {
  width: 8px;
  height: 8px;
  background: #00aaff;
  border-radius: 0;
  box-shadow: 0 0 10px #00aaff, 0 0 20px #00aaff;
  animation: pulseGlow 2s ease-in-out infinite;
}

@keyframes pulseGlow {
  0%, 100% { box-shadow: 0 0 10px #00aaff, 0 0 20px #00aaff; }
  50% { box-shadow: 0 0 5px #00aaff, 0 0 10px #00aaff; }
}

.hud-title-text {
  font-size: 18px;
  font-weight: bold;
  color: #fff;
  letter-spacing: 2px;
  text-shadow: 0 0 10px rgba(0, 170, 255, 0.5);
}

.hud-stats {
  display: flex;
  gap: 24px;
  align-items: center;
}

.stat-item {
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 4px;
}

.stat-label {
  font-size: 11px;
  color: rgba(255, 255, 255, 0.5);
  letter-spacing: 1px;
}

.stat-value {
  font-size: 22px;
  font-weight: bold;
  font-family: 'Courier New', monospace;
  text-shadow: 0 0 10px currentColor;
}

.stat-value.total { color: #fff; }
.stat-value.normal { color: #00aaff; }
.stat-value.warning { color: #ffaa00; }
.stat-value.fault { color: #ff1a1a; }

.stat-separator {
  width: 1px;
  height: 30px;
  background: linear-gradient(180deg, transparent, rgba(0, 170, 255, 0.3), transparent);
}

.hud-time {
  font-size: 12px;
  color: rgba(255, 255, 255, 0.4);
  font-family: 'Courier New', monospace;
  letter-spacing: 1px;
}

/* 霓虹悬浮卡片 */
.roller-tooltip {
  position: absolute;
  z-index: 1000;
  pointer-events: none;
  min-width: 180px;
}

.neon-card {
  background: rgba(2, 5, 10, 0.9);
  border: 1px solid rgba(0, 170, 255, 0.3);
  padding: 16px;
  position: relative;
  overflow: hidden;
}

.neon-card::before {
  content: '';
  position: absolute;
  top: -1px;
  left: -1px;
  right: -1px;
  bottom: -1px;
  border: 1px solid transparent;
  border-image: linear-gradient(45deg, #00aaff, transparent, #00aaff) 1;
  pointer-events: none;
}

.neon-card::after {
  content: '';
  position: absolute;
  top: 0;
  left: -100%;
  width: 100%;
  height: 100%;
  background: linear-gradient(90deg, transparent, rgba(0, 170, 255, 0.1), transparent);
  animation: cardShine 3s linear infinite;
}

@keyframes cardShine {
  0% { left: -100%; }
  100% { left: 100%; }
}

.tooltip-content {
  position: relative;
  z-index: 1;
}

.tooltip-name {
  font-weight: bold;
  font-size: 15px;
  margin-bottom: 8px;
  color: #fff;
  text-shadow: 0 0 5px rgba(0, 170, 255, 0.5);
}

.tooltip-current {
  margin-bottom: 4px;
  color: #aaa;
  font-size: 13px;
}

.tooltip-status {
  font-weight: bold;
  font-size: 13px;
}

/* 底部霓虹图例 */
.status-legend {
  position: absolute;
  bottom: 24px;
  left: 50%;
  transform: translateX(-50%);
  z-index: 10;
  pointer-events: none;
}

.neon-legend {
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 12px;
  padding: 16px 32px;
  background: rgba(2, 5, 10, 0.85);
  border: 1px solid rgba(0, 170, 255, 0.2);
  backdrop-filter: blur(10px);
}

.legend-title {
  font-size: 12px;
  color: rgba(255, 255, 255, 0.5);
  letter-spacing: 3px;
  text-transform: uppercase;
  margin-bottom: 8px;
}

.legend-items {
  display: flex;
  gap: 32px;
}

.legend-item {
  display: flex;
  align-items: center;
  gap: 8px;
}

.legend-dot {
  width: 12px;
  height: 12px;
  border-radius: 0;
  display: inline-block;
  position: relative;
}

.legend-dot::after {
  content: '';
  position: absolute;
  top: -2px;
  left: -2px;
  right: -2px;
  bottom: -2px;
  border: 1px solid currentColor;
  opacity: 0.5;
}

.legend-dot.normal {
  background: #00aaff;
  color: #00aaff;
  box-shadow: 0 0 10px #00aaff, 0 0 20px rgba(0, 170, 255, 0.3);
}

.legend-dot.warning {
  background: #ffaa00;
  color: #ffaa00;
  box-shadow: 0 0 10px #ffaa00, 0 0 20px rgba(255, 170, 0, 0.3);
}

.legend-dot.fault {
  background: #ff1a1a;
  color: #ff1a1a;
  box-shadow: 0 0 10px #ff1a1a, 0 0 20px rgba(255, 26, 26, 0.3);
}

.legend-dot.stopped {
  background: #666666;
  color: #666666;
}

.legend-text {
  color: rgba(255, 255, 255, 0.7);
  font-size: 12px;
  letter-spacing: 1px;
}
</style>
