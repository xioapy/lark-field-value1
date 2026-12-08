'use client'

import { Archive } from 'lucide-react'
import { Button } from '@/components/ui/button'

export function FieldRuleGroupActions({action, archived = false, disabled = false, onAction, onArchive}: {
  action: 'map' | 'delete'; archived?: boolean; disabled?: boolean;
  onAction: (action: 'map' | 'delete') => void; onArchive: () => void;
}) {
  return <div className="flex flex-wrap items-center gap-2">
    <span className="text-sm text-slate-600">组动作</span>
    <Button size="sm" disabled={disabled} variant={!archived && action === 'map' ? 'default' : 'outline'} onClick={() => onAction('map')}>映射</Button>
    <Button size="sm" disabled={disabled} variant={!archived && action === 'delete' ? 'destructive' : 'outline'} onClick={() => onAction('delete')}>删除</Button>
    <Button size="sm" variant="outline" disabled={archived || disabled} onClick={onArchive}><Archive className="mr-2 h-4 w-4" />{archived ? '已归档' : '归档'}</Button>
  </div>
}
