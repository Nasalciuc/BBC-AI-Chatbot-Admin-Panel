import { createFileRoute } from '@tanstack/react-router'
import { Experiments } from '@/features/experiments'

export const Route = createFileRoute('/_authenticated/experiments/')({
  component: Experiments,
})
