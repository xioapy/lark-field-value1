'use client'

import { useCallback, useRef, useState } from 'react'
import { useDropzone } from 'react-dropzone'
import { Upload, File, FolderOpen, X } from 'lucide-react'
import { cn } from '@/lib/utils'
import { getApiBase, uploadDirectory, uploadFile, FileUploadResponse } from '@/lib/api'

type DirectoryInput = HTMLInputElement & {
  webkitdirectory?: boolean
  directory?: boolean
}

interface FileUploadProps {
  value?: FileUploadResponse
  onChange?: (file: FileUploadResponse | undefined) => void
  accept?: string
  label?: string
  disabled?: boolean
  allowDirectory?: boolean
}

export function FileUpload({
  value,
  onChange,
  accept = '.xlsx,.xls',
  label = '上传文件',
  disabled = false,
  allowDirectory = false,
}: FileUploadProps) {
  const [uploading, setUploading] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const directoryInputRef = useRef<DirectoryInput | null>(null)

  // `webkitdirectory` 不是 React 的标准 input prop。通过 DOM 属性显式启用，
  // 避免点击目录按钮时被 react-dropzone 的普通文件选择器抢占。
  const setDirectoryInputRef = useCallback((element: DirectoryInput | null) => {
    directoryInputRef.current = element
    if (!element) return
    element.webkitdirectory = true
    element.directory = true
    element.setAttribute('webkitdirectory', '')
    element.setAttribute('directory', '')
  }, [])

  const onDrop = useCallback(
    async (acceptedFiles: File[]) => {
      if (acceptedFiles.length === 0) return

      const file = acceptedFiles[0]
      setUploading(true)
      setError(null)

      try {
        const result = await uploadFile(file)
        onChange?.(result)
      } catch (err: any) {
        setError(formatUploadError(err))
        onChange?.(undefined)
      } finally {
        setUploading(false)
      }
    },
    [onChange]
  )

  const { getRootProps, getInputProps, isDragActive, open } = useDropzone({
    onDrop,
    accept: {
      'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet': ['.xlsx'],
      'application/vnd.ms-excel': ['.xls'],
    },
    multiple: false,
    // 目录上传有独立 input。禁用 dropzone 点击，保证两个选择器不会竞争。
    noClick: allowDirectory,
    disabled: disabled || uploading,
  })

  const handleRemove = (e: React.MouseEvent) => {
    e.stopPropagation()
    onChange?.(undefined)
  }

  const handleDirectoryChange = async (event: React.ChangeEvent<HTMLInputElement>) => {
    const selectedFiles = Array.from(event.target.files || [])
    event.target.value = ''
    if (selectedFiles.length === 0) return

    const invalidFile = selectedFiles.find(
      (file) => !/^.+-新增参数\.xlsx$/.test(file.name)
    )
    if (invalidFile) {
      setError(`目录文件名必须为“分类-新增参数.xlsx”：${invalidFile.name}`)
      onChange?.(undefined)
      return
    }

    const relativePath = selectedFiles[0].webkitRelativePath
    const directoryName = relativePath.split('/')[0] || '新增参数目录'
    setUploading(true)
    setError(null)
    try {
      const result = await uploadDirectory(selectedFiles, directoryName)
      onChange?.(result)
    } catch (err: unknown) {
      setError(formatUploadError(err))
      onChange?.(undefined)
    } finally {
      setUploading(false)
    }
  }

  if (value) {
    return (
      <div
        className={cn(
          'flex items-center justify-between p-3 border rounded-md bg-muted/50',
          disabled && 'opacity-50'
        )}
      >
        <div className="flex items-center gap-3">
          {value.kind === 'directory' ? (
            <FolderOpen className="h-5 w-5 text-blue-600" />
          ) : (
            <File className="h-5 w-5 text-muted-foreground" />
          )}
          <div>
            <p className="text-sm font-medium">{value.filename}</p>
            <p className="text-xs text-muted-foreground">
              {value.kind === 'directory'
                ? `${value.file_count || 0} 个 Excel · ${formatFileSize(value.size)}`
                : formatFileSize(value.size)}
            </p>
          </div>
        </div>
        {!disabled && (
          <button
            type="button"
            onClick={handleRemove}
            className="flex h-11 w-11 items-center justify-center rounded hover:bg-muted focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
            aria-label="移除已上传内容"
          >
            <X className="h-4 w-4" />
          </button>
        )}
      </div>
    )
  }

  return (
    <div
      {...getRootProps()}
      className={cn(
        'border-2 border-dashed rounded-md p-6 text-center cursor-pointer transition-colors',
        isDragActive
          ? 'border-primary bg-primary/5'
          : 'border-muted-foreground/25 hover:border-primary/50',
        (disabled || uploading) && 'opacity-50 cursor-not-allowed'
      )}
    >
      <input {...getInputProps()} />
      {allowDirectory && (
        <input
          type="file"
          multiple
          className="hidden"
          onChange={handleDirectoryChange}
          ref={setDirectoryInputRef}
        />
      )}
      {uploading ? (
        <div className="flex flex-col items-center gap-2">
          <div className="animate-spin rounded-full h-8 w-8 border-b-2 border-primary" />
          <p className="text-sm text-muted-foreground">上传中...</p>
        </div>
      ) : (
        <div className="flex flex-col items-center gap-2">
          <Upload className="h-8 w-8 text-muted-foreground" />
          <p className="text-sm font-medium">{label}</p>
          <p className="text-xs text-muted-foreground">
            {allowDirectory ? '拖拽 Excel 文件到此处，或选择上传方式' : '拖拽文件或点击上传 Excel 文件'}
          </p>
          {allowDirectory && (
            <div className="flex flex-col items-stretch gap-2 sm:flex-row sm:justify-center">
              <button
                type="button"
                className="inline-flex min-h-11 items-center justify-center gap-2 rounded-md border bg-background px-4 text-sm font-medium transition-colors hover:bg-muted focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
                onClick={(event) => {
                  event.stopPropagation()
                  open()
                }}
              >
                <File className="h-4 w-4" />
                选择单个 Excel
              </button>
              <button
                type="button"
                className="inline-flex min-h-11 items-center gap-2 rounded-md border bg-background px-4 text-sm font-medium transition-colors hover:bg-muted focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
                onClick={(event) => {
                  event.stopPropagation()
                  directoryInputRef.current?.click()
                }}
              >
                <FolderOpen className="h-4 w-4" />
                选择新增参数目录
              </button>
            </div>
          )}
        </div>
      )}
      {error && <p className="text-sm text-destructive mt-2" role="alert">{error}</p>}
    </div>
  )
}

function formatUploadError(error: unknown): string {
  const detail = (error as any)?.response?.data?.detail
  if (typeof detail === 'string' && detail.trim()) return detail
  if (Array.isArray(detail)) {
    const messages = detail
      .map((item) => {
        if (typeof item === 'string') return item
        if (item && typeof item.msg === 'string') return item.msg
        return ''
      })
      .filter(Boolean)
    if (messages.length > 0) return messages.join('; ')
  }
  if (!(error as any)?.response) {
    return `无法连接后端服务（${getApiBase()}），请确认后端已经启动`
  }
  return '上传失败'
}

function formatFileSize(bytes: number): string {
  if (bytes < 1024) return bytes + ' B'
  if (bytes < 1024 * 1024) return (bytes / 1024).toFixed(1) + ' KB'
  return (bytes / (1024 * 1024)).toFixed(1) + ' MB'
}
