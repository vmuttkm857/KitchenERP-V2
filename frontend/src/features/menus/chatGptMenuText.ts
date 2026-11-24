import { reorderMenuDishesByColumns } from './menuPlacement.js'
import type { MenuAggregate } from './types'

const weekdays = '日一二三四五六'

const analysisTask = `【分析任務】

請先閱讀所有提供的菜單。

本次只需要針對標示為「本次修改目標」的菜單提出改善建議，其餘菜單僅供參考。

請分析：

1. 不同菜單中重複出現的菜色。
2. 相同或相似菜名是否過於集中。
3. 從菜名能初步辨識的食材及烹調方式是否缺乏變化。
4. 是否有適合替換的菜色或新的菜名建議。
5. 是否適合醫院中央廚房大量製作。

請盡量保留目標菜單原本的日期、餐別及菜色配置，優先提出局部替換建議，不要直接改寫全部菜單。

請使用繁體中文回答。

如果無法從菜名判斷實際食材、配方或烹調方式，必須說明不確定，不要自行當作已確認資訊。`

function oneLine(value: string | null | undefined, fallback: string) {
  return value?.replace(/\s+/gu, ' ').trim() || fallback
}

export function formatChatGptMenuText(menus: MenuAggregate[], targetId: string) {
  const target = menus.find(item => item.menu.id === targetId)
  if (!target || new Set(menus.map(item => item.menu.id)).size !== menus.length) {
    throw new Error('請從已選菜單指定一份修改目標。')
  }
  const ordered = [target, ...menus.filter(item => item !== target)]
  const sections = ordered.map(({ menu, dates, meal_types, meal_type_columns, slots }, index) => {
    const slotByDateAndMeal = new Map(slots.map(slot => [`${slot.menu_date}:${slot.menu_meal_type_id}`, slot]))
    const storedMealIds = new Set(slots.map(slot => slot.menu_meal_type_id))
    const meals = meal_types.filter(meal => meal.is_active || storedMealIds.has(meal.id))
      .sort((a, b) => a.sort_order - b.sort_order || a.id.localeCompare(b.id))
    const lines = [
      `【菜單 ${index + 1}｜${index === 0 ? '本次修改目標' : '僅供參考'}】`,
      `菜單名稱：${oneLine(menu.name, '未命名')}`,
      `菜單類型：${oneLine(menu.category_name, '未分類')}`,
      `日期範圍：${menu.start_date} ～ ${menu.end_date}`,
    ]
    if (!menu.is_active) lines.push('菜單狀態：已停用')

    dates.forEach((date, day) => {
      const weekday = weekdays[new Date(`${date}T00:00:00Z`).getUTCDay()]
      lines.push('', `${date}（${weekday}）｜第 ${day + 1} 天`)
      for (const meal of meals) {
        const dishes = slotByDateAndMeal.get(`${date}:${meal.id}`)?.dishes ?? []
        const heading = `${oneLine(meal.name, '未命名餐別')}${meal.is_active ? '' : '（已停用）'}：`
        if (dishes.length === 0) {
          lines.push(`${heading}尚未排菜`)
          continue
        }
        lines.push(heading)
        for (const dish of reorderMenuDishesByColumns(dishes, meal_type_columns, meal.id)) {
          lines.push(`- ${oneLine(dish.dish_name, '未提供菜色名稱')}`)
        }
      }
      if (!meals.length) lines.push('尚未設定啟用餐別或排菜紀錄')
    })
    return lines.join('\n')
  })
  return [...sections, analysisTask].join('\n\n')
}
